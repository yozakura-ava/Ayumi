"""Production forward test runner wiring the full Ayumi signal pipeline."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from common.logging_config import setup_logging
from confidence.engine import ConfidenceEngine
from confidence.gates import GateConfig
from orchestrator.signal_orchestrator import (
    OrchestratedOrder,
    OrchestratorTradeSignal,
    SignalOrchestrator,
)
from orchestrator.strategy_adapter import StrategyAdapter
from risk.edge_telemetry import EdgeTelemetryTracker

# Import the canonical trading-date helper from ftmo_guard — do NOT duplicate it.
# The daily reset boundary is FTMO-defined: midnight Europe/Prague (CE(S)T).
from risk.ftmo_guard import _trading_date
from risk.profile_router import ProfileRouter
from risk.regime_thresholds import Regime, RegimeAwareThresholds
from risk.sl_position_sizer import SLPositionSizer
from risk.state_persistence import StatePersistence

# Phase 0 forward-test diagnostics — mirror PaperTrader wiring.
# The blend-mode pipeline does NOT route through PaperTrader.process_signal
# (the adapter short-circuits in blend mode), so we wire the recorder
# directly into the runner to keep signal_stats.jsonl up to date.
from signal_engine.signal_stats import HeartbeatRecorder, SignalRecord, SignalStatsRecorder

logger = logging.getLogger("ayumi.forward_test")

_DEFAULT_STATS_LOG_PATH = "data/signal_stats.jsonl"
# Sidecar heartbeat log path (card 9f427c3b): same directory as the main
# stats log so the operator sees both files side-by-side. Derived from
# the configured stats_log_path when present, otherwise falls back to
# the default location.
_DEFAULT_HEARTBEAT_LOG_PATH = "data/signal_stats.heartbeat.jsonl"
_HEARTBEAT_ENV_VAR = "STATS_HEARTBEAT_LOG_PATH"

# Card 54a2457e: durable position_id → entry-context join. The in-memory
# maps (_open_positions / position→signal) are wiped at every restart, so
# closes for positions opened under a previous process land with
# symbol='unknown', cell 'live:unknown@unknown', null price/R. This JSONL
# store (append-only, atomic single-line appends, HR43 append-safe) keeps
# the join alongside the sizer persistence so the close path can resolve
# symbol/cell/entry/SL/TP/risk for ANY position, even with no in-memory
# context. INLINE in blend_runner.py by card contract — no new module.
_DEFAULT_POSITION_CONTEXT_PATH = "data/blend_position_context.jsonl"
_POSITION_CONTEXT_ENV_VAR = "BLEND_POSITION_CONTEXT_PATH"

# ---------------------------------------------------------------------------
# Per-account scoping (card 0d5597f6)
# ---------------------------------------------------------------------------
# Card 0d5597f6: the RSI v2 live artifacts dir, the ladder-state snapshot
# and the durable position-context store MUST be per ACCOUNT. Both roster
# units share one working directory, so the historic cwd-relative defaults
# (``data/rsi_v2/live``, ``data/blend_position_context.jsonl``) resolved to
# the SAME files for two different broker accounts — slot-B restored
# slot-A's ladder snapshot and both accounts shared one position-context
# store.
#
# Scoping rules (single source of truth — the launcher and the engine
# resolve the SAME paths from the SAME helpers):
#   * ``RSI_V2_LIVE_ARTIFACTS_DIR`` set  -> the operator pinned that dir
#     to THIS account; it is used verbatim (legacy owner) so its history
#     is never orphaned;
#   * unset -> per-account dir ``data/rsi_v2/live/<account_key>/`` and
#     per-account store ``data/blend_position_context/<account_key>.jsonl``.
# A scoped account NEVER reads the historical shared files (that is the
# cross-slot contamination this card removes).
_ACCOUNT_SCOPE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_LEGACY_LIVE_ROOT = "data/rsi_v2/live"
_LEGACY_POSITION_CONTEXT = "data/blend_position_context.jsonl"
_SCOPED_POSITION_CONTEXT_ROOT = "data/blend_position_context"


def resolve_account_scope(account_raw: Any = None,
                          repo_root: Path | None = None
                          ) -> tuple[Optional[str], Optional[str]]:
    """Resolve ``(account_id, scope_key)`` for one roster/account.

    Card 0d5597f6. Resolution order for the RAW value: the caller's
    explicit value (the per-account unit's ``AYUMI_ROSTER_ACCOUNT`` or the
    roster config's ``account``) — the caller decides precedence.

    * a numeric id passes through;
    * a slot alias (``ACCT_SLOT_*``) resolves to the real account id via
      the gitignored ``config/engines/<slot>/account.local.yaml``
      (:mod:`forex_bot.slot_accounts`);
    * an UNRESOLVABLE alias yields ``account_id=None`` (FAIL-CLOSED — never
      a fabricated id, never the broker's default account) and a scope key
      of the sanitized alias token, so the artifact paths stay
      per-account-unique (never shared) even when the id is unknown.

    Returns ``(account_id, scope_key)``; both None when nothing is
    resolvable.
    """
    raw = str(account_raw or "").strip()
    if not raw:
        return None, None
    if raw.upper().startswith("ACCT_SLOT_"):
        token = raw.upper()
        try:
            from forex_bot.slot_accounts import resolve_account

            root = repo_root or (Path(__file__).resolve().parents[3])
            resolved = str(resolve_account(root, token) or "").strip()
        except Exception as exc:  # noqa: BLE001 — fail-closed, loud
            logger.warning(
                "slot alias %s unresolved for the account scope (%r) — "
                "account_id stays None (fail-closed) and the artifact scope "
                "key falls back to the sanitized alias token (card 0d5597f6)",
                token, exc,
            )
            resolved = ""
        if resolved and _ACCOUNT_SCOPE_RE.fullmatch(resolved):
            return resolved, resolved
        return None, (token if _ACCOUNT_SCOPE_RE.fullmatch(token) else None)
    if not _ACCOUNT_SCOPE_RE.fullmatch(raw):
        return None, None
    return raw, raw


def account_scoped_live_dir(scope_key: Optional[str],
                            env_dir: str | None = None) -> Path:
    """Per-account RSI v2 live artifacts dir (card 0d5597f6).

    ``env_dir`` (the operator's ``RSI_V2_LIVE_ARTIFACTS_DIR``) wins
    verbatim — that deployment owns the dir and its history stays
    readable (back-compat for the slot-A live dir). Without it the dir is
    derived per account: ``data/rsi_v2/live/<scope_key>/``.
    """
    pinned = (env_dir or "").strip()
    if pinned:
        return Path(pinned)
    if not scope_key:
        return Path(_LEGACY_LIVE_ROOT)
    return Path(_LEGACY_LIVE_ROOT) / scope_key


def account_scoped_position_context_path(scope_key: Optional[str],
                                         legacy_shared: bool = False) -> str:
    """Per-account durable position-context store path (card 0d5597f6).

    ``data/blend_position_context/<scope_key>.jsonl`` for a scoped
    account. ``legacy_shared`` (a deployment pinned to the shared live
    dir via ``RSI_V2_LIVE_ARTIFACTS_DIR``) keeps the historic shared
    store so that deployment's history is not orphaned — it is the only
    writer of that file.
    """
    if legacy_shared or not scope_key:
        return _LEGACY_POSITION_CONTEXT
    return str(Path(_SCOPED_POSITION_CONTEXT_ROOT) / f"{scope_key}.jsonl")


def legacy_shared_deployment() -> bool:
    """True when this deployment is pinned to the shared legacy artifacts
    dir (``RSI_V2_LIVE_ARTIFACTS_DIR`` set) — the deployment that keeps
    the historic shared ladder/position-context files readable."""
    return bool((os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR") or "").strip())

# Card 4efc2be8: close-side exit-reason taxonomy values the caller may
# hand in pre-classified (``broker`` = broker-side close with no
# attributable tracked level — never a silent ``manual``).
_EXIT_REASON_BROKER = "broker"


def _ensure_rsi_v2_importable():
    """Put ``<repo>/scripts`` on sys.path so ``import rsi_v2`` resolves.

    The running service PYTHONPATH covers ``src`` and ``src/forex_bot``
    only; ``rsi_v2`` lives in ``scripts/rsi_v2``. Mirror the bootstrap
    used by ``_get_live_emitter`` (parents[3] = repo root from
    ``src/forex_bot/forward_test/blend_runner.py``).
    """
    scripts_dir = str(Path(__file__).resolve().parents[3] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)


def classify_close_exit_reason(*, exit_price=None, entry_price=None,
                               sl_price=None, tp_price=None,
                               ladder_rung=None, manual=False,
                               has_close_detail=False):
    """Classify ONE close BEFORE ``on_fill`` (card 4efc2be8).

    Order of evidence (most-trusted first):
      1. ladder controller rung verdict → ``ladder_rung_N``;
      2. price-vs-SL/TP geometry → ``tp`` / ``sl`` — evaluated BEFORE the
         manual flag so a manual short-circuit can never mask a real
         level match (a genuinely manual close away from both levels
         still classifies ``manual``);
      3. roster/operator-requested close → ``manual``;
      4. broker close detail with no attributable level →
         ``server-closed`` (card 21f19906 lineage);
      5. unknown/ambiguous → ``broker`` — never a silent ``manual``.

    Returns ``(reason, basis)``.
    """
    if ladder_rung is not None:
        try:
            _rung = int(ladder_rung)
        except (TypeError, ValueError):
            _rung = None
        if _rung is not None and _rung > 0:
            return (
                f"ladder_rung_{_rung}",
                "ladder controller resolved this close as a rung slice/terminal",
            )
    _ensure_rsi_v2_importable()
    from rsi_v2.exit_ledger import (
        EXIT_REASON_SL,
        EXIT_REASON_TP,
        classify_exit_reason,
    )
    _reason, _basis = classify_exit_reason(
        exit_price=exit_price,
        entry_price=entry_price,
        sl_price=sl_price,
        tp_price=tp_price,
        manual=False,
        has_close_detail=False,
    )
    if _reason in (EXIT_REASON_TP, EXIT_REASON_SL):
        return _reason, _basis
    if manual:
        return (
            "manual",
            "close explicitly requested by the operator/roster close path",
        )
    if has_close_detail:
        return (
            "server-closed",
            "closing deal served with closePositionDetail; close reason is "
            "not on the broker wire and no tracked SL/TP matched",
        )
    return (
        _EXIT_REASON_BROKER,
        "broker-side close with no attributable tracked level (card "
        "4efc2be8: never silently manual)",
    )


class BlendForwardTestRunner:
    """Production forward test runner wiring the full Ayumi signal pipeline.

    Wires: confidence engine → profile router → position sizer → orchestrator.
    Handles state persistence across restarts via StatePersistence.

    Supports registering ISignalStrategy instances (e.g. TTCXAUUSDStrategy)
    which are evaluated on each bar and routed through the blend pipeline.
    """

    """Production forward test runner wiring the full Ayumi signal pipeline.

    Wires: confidence engine → profile router → position sizer → orchestrator.
    Handles state persistence across restarts via StatePersistence.
    """

    def __init__(self, config: dict):
        """
        config keys:
        - account_balance: float
        - risk_per_trade_pct: float (default 0.005)
        - daily_risk_cap_pct: float (default 0.03)
        - max_sniper: int (default 3)
        - max_swarm: int (default 5)
        - spread_pips: dict per symbol
        - atr_cache_path: str
        - state_path: str
        - log_level: str
        - stats_log_path: str (default ``data/signal_stats.jsonl``) —
          JSONL destination for the runner-attached signal-stats recorder.
          Override (typically for tests) by passing ``stats_log_path`` in
          the config dict or by setting the ``STATS_LOG_PATH`` env var.
        """
        self._config = config
        self._balance = config["account_balance"]

        # Setup logging
        setup_logging(level=config.get("log_level", "INFO"))

        # Phase 0 forward-test diagnostics: the SignalStatsRecorder mirrors
        # what PaperTrader does in non-blend mode. The blend-mode signal
        # pipeline does NOT route through PaperTrader (the adapter short-
        # circuits in blend mode and returns the trade signal directly),
        # so without this wiring the JSONL file goes silent the moment
        # blend_mode=True is enabled. Lazy-init keeps unit tests that
        # never invoke on_signal() free of file-system side effects.
        self._stats_log_path: str = (
            config.get("stats_log_path") or os.environ.get("STATS_LOG_PATH") or _DEFAULT_STATS_LOG_PATH
        )
        self._stats_recorder: SignalStatsRecorder | None = None
        # Phase 0 forward-test heartbeat (card 9f427c3b): low-frequency
        # "alive" signal emitted to data/signal_stats.heartbeat.jsonl so a
        # multi-day signal_stats.jsonl freeze is distinguishable from
        # writer death. Counters are incremented at the top of
        # on_signal(); the heartbeat writer decides when to emit based
        # on a rolling-window throttle (default 1h). Failures are non-
        # fatal — heartbeat observability is best-effort and must never
        # block the live trading pipeline.
        # When no explicit override is supplied the heartbeat path
        # mirrors ``stats_log_path`` (same directory, sibling filename)
        # so unit tests that redirect the stats log to a tmp_path
        # automatically redirect the heartbeat too — keeping the
        # ``_isolate_repo_data_writes`` autouse fixture happy.
        self._heartbeat_log_override: str | None = (
            config.get("heartbeat_log_path") or os.environ.get(_HEARTBEAT_ENV_VAR)
        )
        self._heartbeat_log_path: str | None = self._heartbeat_log_override
        self._heartbeat: HeartbeatRecorder | None = None

        # Card 0d5597f6: the broker account this runner trades on, and the
        # artifact/state scope key derived from it. ``account_id`` rides on
        # every emitted ledger row; the scope key selects this account's
        # OWN artifacts dir, ladder-state snapshot and position-context
        # store (two roster units share one cwd — never one file).
        self._account_id: Optional[str] = (
            str(config.get("account_id") or "").strip() or None
        )
        self._account_scope_key: Optional[str] = (
            str(config.get("account_scope_key") or "").strip() or None
        ) or self._account_id
        # RSI v2 B1a (card 3a4b6f1a): live-side per-trade emission into
        # versioned tft_trade_v1 artifacts (spec RSI2-1/15 — NOT the notes'
        # tft_raw sketch). DISABLED unless configured: the live launcher
        # (config key ``rsi_v2_live_artifacts_dir`` or env
        # ``RSI_V2_LIVE_ARTIFACTS_DIR``) opts in, so unit tests and the
        # broker regression see zero behavior change by default. Lazy-init
        # mirrors _get_stats_recorder; failures are LOUD but never fatal.
        self._live_emission_dir: str = (
            config.get("rsi_v2_live_artifacts_dir")
            or os.environ.get("RSI_V2_LIVE_ARTIFACTS_DIR")
            or ""
        )
        if not self._live_emission_dir and self._account_scope_key:
            # Card 0d5597f6: the operator did not pin a dir for this
            # account — derive a PER-ACCOUNT dir so a scoped roster keeps
            # its live emission (ladder gate C + ledger rows) instead of
            # silently going dormant, and so two accounts never share one
            # artifacts dir. The pinned env/config dir still wins verbatim.
            self._live_emission_dir = str(
                account_scoped_live_dir(self._account_scope_key)
            )
            logger.info(
                "RSI v2 live artifacts dir derived per account: %s",
                self._live_emission_dir,
            )
        self._live_emission_service: str = config.get("service_name", "blend_forward_test")
        self._live_emitter = None  # lazy: None = disabled or init failed (retried)
        self._ladder_attribution_provider = None  # engine-injected (phase 2d)
        # One-shot attribution override (card 42c968e7, Rin review M1): the
        # engine forwards the terminal verdict's rung_actions BEFORE the
        # controller pops the state — the provider lookup at emission time
        # returns [] for a terminal close (state already popped), so the
        # last verdict's actions ride this one-shot slot instead.
        self._ladder_attribution_override: list | None = None

        # Build pipeline components
        spread_pips = config.get("spread_pips", {})
        gate_config = GateConfig(
            default_max_spread=2.0,
            symbol_max_spreads=spread_pips,
        )
        self._engine = ConfidenceEngine(gate_config)

        self._router = ProfileRouter(
            sniper_threshold=0.70,
            swarm_threshold=0.40,
            max_sniper=config.get("max_sniper", 3),
            max_swarm=config.get("max_swarm", 5),
        )

        self._sizer = SLPositionSizer(
            account_balance=self._balance,
            risk_per_trade_pct=config.get("risk_per_trade_pct", 0.005),
            daily_risk_cap_pct=config.get("daily_risk_cap_pct", 0.03),
        )

        self._adapter = StrategyAdapter()
        self._orchestrator = SignalOrchestrator(
            confidence_engine=self._engine,
            profile_router=self._router,
            position_sizer=self._sizer,
            account_balance=self._balance,
        )

        # Phase 4: Regime-aware risk sizing
        self._regime_thresholds = RegimeAwareThresholds()
        self._current_regime: Regime = Regime.STABLE
        self._regime_history: list = []

        # PartB-2 (card 9351d23d): per-symbol H1 frame folded from M15 bars
        # for RegimeDetector context labeling on ledger rows. Strictly
        # observational — never gates a trade.
        self._h1_frames: dict[str, dict] = {}
        self._h1_detectors: dict[str, Any] = {}

        # Phase 4.2: Edge telemetry (R-multiple expectancy per strategy × symbol)
        self._edge_tracker = EdgeTelemetryTracker()

        # State persistence
        self._persistence = StatePersistence(
            state_path=config.get("state_path", "data/risk_state.json"),
        )

        # Registered strategies (ISignalStrategy instances)
        self._strategies: list = []

        # Track open positions for fill handling
        self._open_positions: dict[str, dict] = {}
        self._current_day: Optional[str] = None

        # Phase 6A: position_id → signal_id mapping for close() wiring.
        # Populated by register_position_mapping() when the engine links
        # a PaperTrader position_id to the blend_runner's signal_id.
        self._position_id_to_signal_id: dict[str, str] = {}
        self._signal_id_to_position_id: dict[str, str] = {}
        self._unmapped_signal_ids: deque[str] = deque()
        self._mapped_signal_ids: set[str] = set()

        # The engine normally creates the PaperTrader after this runner.  A
        # caller may still bind one explicitly (or pass it in config) so a
        # missing Position can be mirrored at the existing mapping boundary.
        self._paper_trader = config.get("paper_trader")

        # Card 54a2457e: durable position-context store (lazy — no disk
        # touch until first record/lookup, mirroring _get_stats_recorder).
        # Card 0d5597f6: the default path is now PER ACCOUNT — two roster
        # units sharing one cwd must never share one store. A deployment
        # pinned to the shared legacy artifacts dir keeps the historic
        # shared store readable (it is the only writer of that file).
        self._position_context_path: str = (
            config.get("position_context_path")
            or os.environ.get(_POSITION_CONTEXT_ENV_VAR)
            or account_scoped_position_context_path(
                self._account_scope_key,
                legacy_shared=legacy_shared_deployment(),
            )
        )
        self._position_context: dict[str, dict] | None = None
        self._position_context_loaded = False

    def get_edge_tracker(self) -> EdgeTelemetryTracker:
        """Return the EdgeTelemetryTracker instance for this runner.

        Card d8c2a10b: the launch script's periodic health loop calls
        ``write_state_snapshot()`` on the tracker to reconcile the canonical
        observability path (data/edge_telemetry_state.json) with the
        operational cadence. Returning the live instance avoids the loader
        from re-reading the trade JSONL and prevents double-counting.
        """
        return self._edge_tracker

    # ------------------------------------------------------------------
    # Phase 0 forward-test diagnostics (signal_stats wiring)
    # ------------------------------------------------------------------
    def _get_stats_recorder(self) -> SignalStatsRecorder:
        """Lazy-init the SignalStatsRecorder on first use.

        Mirrors :meth:`PaperTrader._get_stats_recorder` (non-blend path).
        Kept off the constructor so existing tests that don't touch the
        stats log don't pay any startup cost and so the runner can be
        instantiated before the first signal without leaving a half-
        initialised file on disk. The recorder opens with ``append``
        semantics via :meth:`SignalStatsRecorder._append_line` (atomic
        temp + ``os.replace``) so a simulated clean process restart that
        re-instantiates against the same ``log_path`` will append cleanly
        rather than truncate.
        """
        if self._stats_recorder is None:
            self._stats_recorder = SignalStatsRecorder(
                log_path=self._stats_log_path,
            )
        return self._stats_recorder

    def _get_heartbeat(self) -> HeartbeatRecorder:
        """Lazy-init the HeartbeatRecorder (card 9f427c3b).

        Mirrors :meth:`_get_stats_recorder` so heartbeat creation has
        zero cost for runners that never invoke ``on_signal`` (the only
        place that increments the rolling-window counters).

        Path resolution:
        - explicit override (config ``heartbeat_log_path`` or
          ``STATS_HEARTBEAT_LOG_PATH`` env var) wins if set;
        - otherwise derive from ``stats_log_path`` by replacing the
          ``.jsonl`` suffix with ``.heartbeat.jsonl`` so the heartbeat
          sidecar lives next to the stats log;
        - if neither override nor stats_log_path is set, fall back to
          ``data/signal_stats.heartbeat.jsonl``.
        """
        if self._heartbeat is None:
            if self._heartbeat_log_path is None:
                base = self._stats_log_path or _DEFAULT_STATS_LOG_PATH
                if base.endswith(".jsonl"):
                    derived = base[: -len(".jsonl")] + ".heartbeat.jsonl"
                else:
                    derived = base + ".heartbeat.jsonl"
                self._heartbeat_log_path = derived
            self._heartbeat = HeartbeatRecorder(
                log_path=self._heartbeat_log_path,
            )
        return self._heartbeat

    def set_ladder_attribution_provider(self, provider) -> None:
        """Card 42c968e7 phase 2d (AC3): the engine injects a callable
        ``position_id -> list[rung-action-dict]`` so every close verdict
        row can carry per-rung attribution (rung index, r-multiple,
        volume closed, sl_before/after). Empty/None results emit nothing
        (baseline rows byte-identical to pre-ladder shape)."""
        self._ladder_attribution_provider = provider

    def set_ladder_attribution_override(self, actions: list | None) -> None:
        """Arm a ONE-SHOT attribution override consumed by the next emitted
        close row when the provider lookup comes back empty (terminal close:
        controller state already popped). Consumed-and-cleared on use."""
        self._ladder_attribution_override = list(actions or []) or None

    def _get_live_emitter(self):
        """Lazy-init the RSI v2 live emission emitter (card 3a4b6f1a).

        Returns None when emission is disabled (no artifacts dir configured)
        or when initialization failed — init failures log a LOUD ERROR and
        are retried on the next verdict, so a transient FS failure cannot
        permanently silence emission. Mirrors the _get_stats_recorder
        lazy pattern (zero cost for runners that never trade).
        """
        if not self._live_emission_dir:
            return None
        if self._live_emitter is not None:
            return self._live_emitter
        try:
            repo_root = Path(__file__).resolve().parents[3]
            scripts_dir = str(repo_root / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            from rsi_v2.live_emission import (
                LiveRunIdentity,
                LiveTradeEmitter,
                resolve_code_commit,
            )

            identity = LiveRunIdentity(
                service=self._live_emission_service,
                code_commit=resolve_code_commit(repo_root),
                run_start=datetime.now(timezone.utc),
            )

            # Card 0d5597f6: every emitted row carries the broker account
            # it belongs to. The attribute is injected on the row the
            # emitter is about to write (top level, next to the contract
            # fields) — the contract validator checks field PRESENCE, so
            # the extra top-level field is contract-safe and the
            # exactly-once keying is untouched.
            account_id = self._account_id

            class _AccountScopedEmitter(LiveTradeEmitter):
                """Emitter that stamps ``account_id`` on every row.

                Card 0d5597f6. Injection happens in ``_emit`` — the ONE
                seam every row shape (fill / close / rejection /
                pre-built exit-ledger row) passes through — so no row can
                reach the ledger without its account.
                """

                def _emit(self, event, row, alias_row_key=None):
                    if account_id and isinstance(row, dict):
                        row = {**row, "account_id": account_id}
                    return super()._emit(event, row, alias_row_key=alias_row_key)

            self._live_emitter = _AccountScopedEmitter(
                artifacts_dir=self._live_emission_dir, run=identity,
            )
            logger.info(
                "RSI v2 live emission enabled — artifacts=%s run_id=%s",
                self._live_emission_dir,
                identity.run_id,
            )
        except Exception as exc:  # noqa: BLE001 — LOUD, non-fatal, retried
            logger.error(
                "RSI v2 live emission init FAILED (non-fatal, retried on "
                "next verdict): %r",
                exc,
            )
            return None
        return self._live_emitter

    def _entry_sizing_meta(self, *, risk_amount: Any, lots: Any,
                           symbol: Any = None) -> dict:
        """Card eb8063b8 AC3: the shared sizing + memo meta block for entry
        (fill) rows. ONE implementation lives in rsi_v2.live_emission —
        downstream cards import it; components the tracked order context
        does not carry stay None-with-reason, never silently defaulted.

        PartB-2 (card 9351d23d): when a per-symbol H1 frame is available,
        ``regime_label`` carries the RegimeDetector H1 label (observational
        only); otherwise it stays None-with-reason."""
        try:
            from rsi_v2.live_emission import memo_meta_block, sizing_meta_block
            meta = sizing_meta_block(
                sizing_source=("tracked-order" if (risk_amount or lots) else None),
                pip_value_per_lot_used=None,  # not tracked on order context
                risk_amount_target=risk_amount if risk_amount else None,
                risk_amount_implied=None,  # needs sl-dist x pip value x lots
            )
            meta.update(memo_meta_block(
                regime_label=(self._regime_label_for(symbol) if symbol else None),
            ))
            return meta
        except Exception as exc:  # noqa: BLE001 — ledger-only, never fatal
            logger.error("RSI v2 sizing meta build failed (non-fatal): %r", exc)
            return {}

    # ── PartB-2 regime context capture (card 9351d23d) ────────────────

    _H1_M15_PER_BAR = 4   # detector convention: H1 = 4 M15 bars by count
    _H1_MAX_BARS = 600    # bounded series (≈25 days of M15 per symbol)

    def observe_bars_for_regime(self, symbol: Any, bars: list) -> None:
        """Fold new M15 bars into the per-symbol H1 frame (PartB-2).

        Aggregates 4 M15 bars per H1 bar by bar count (the detector's own
        higher-timeframe convention). Bars are de-duplicated by ``.time``
        against the last-seen timestamp so repeated rolling windows never
        re-count; bars without a usable ``.time`` are assumed new.
        Strictly observational: any failure logs ERROR and never raises.
        """
        if not bars:
            return
        try:
            frame = self._h1_frames.setdefault(
                str(symbol),
                {"highs": [], "lows": [], "closes": [], "part": None,
                 "last_ts": None},
            )
            for b in bars:
                ts = getattr(b, "time", None)
                if ts is not None and frame["last_ts"] is not None \
                        and ts <= frame["last_ts"]:
                    continue
                if ts is not None:
                    frame["last_ts"] = ts
                part = frame["part"]
                if part is None:
                    part = {
                        "high": float(getattr(b, "high", 0.0)),
                        "low": float(getattr(b, "low", 0.0)),
                        "close": float(getattr(b, "close", 0.0)),
                        "n": 1,
                    }
                else:
                    part["high"] = max(part["high"], float(getattr(b, "high", 0.0)))
                    part["low"] = min(part["low"], float(getattr(b, "low", 0.0)))
                    part["close"] = float(getattr(b, "close", 0.0))
                    part["n"] += 1
                if part["n"] >= self._H1_M15_PER_BAR:
                    frame["highs"].append(part["high"])
                    frame["lows"].append(part["low"])
                    frame["closes"].append(part["close"])
                    frame["part"] = None
                    excess = len(frame["closes"]) - self._H1_MAX_BARS
                    if excess > 0:
                        del frame["highs"][:excess]
                        del frame["lows"][:excess]
                        del frame["closes"][:excess]
                else:
                    frame["part"] = part
        except Exception as exc:  # noqa: BLE001 — observational, never fatal
            logger.error("PartB-2 H1 frame update failed (non-fatal): %r", exc)

    def _regime_label_for(self, symbol: Any) -> Any:
        """RegimeDetector H1 label for ``symbol`` (PartB-2, card 9351d23d).

        Returns the regime value string of the last COMPLETED H1 bar, or
        None when there is insufficient history / the detector is still in
        warm-up / anything failed — never a fabricated fallback (the
        detector's own QUIET fallback is deliberately not surfaced here so
        no-data cannot masquerade as a quiet regime). Never raises."""
        try:
            frame = self._h1_frames.get(str(symbol))
            if not frame or len(frame["closes"]) < 20:
                return None
            from regime.detector import RegimeDetector
            detector = self._h1_detectors.get(str(symbol))
            if detector is None:
                detector = RegimeDetector()
                self._h1_detectors[str(symbol)] = detector
            series = detector.detect(frame["highs"], frame["lows"],
                                     frame["closes"])
            valid = series.dropna()
            if valid.empty:
                return None
            return str(valid.iloc[-1].value)
        except Exception as exc:  # noqa: BLE001 — observational, never fatal
            logger.error("PartB-2 regime label failed (non-fatal): %r", exc)
            return None

    def reconcile_exits_from_deals(
        self,
        deals: list[dict],
        *,
        manual_position_ids: list[str] | set[str] | None = None,
        broker_open_positions: dict[str, Any] | set[str] | None = None,
    ) -> dict:
        """Card eb8063b8 AC2: startup reconcile of exits that happened while
        the roster was down.

        ``deals`` comes from a ``BrokerClient.deals_history`` pull over the
        EXISTING broker IPC (never a second cTrader session) — this method
        opens no connections itself. Tracked entry contexts (still-known
        position mappings) enrich the recovered rows with symbol/SL/TP/risk
        so tp/sl/manual classification works; everything else lands with
        honest ``unknown``/``server-closed`` reasons + notes — never
        silently dropped. LOUD-not-fatal: failures return an error summary.
        """
        try:
            emitter = self._get_live_emitter()
            if emitter is None:
                return {"reconcile_skipped": "live emission disabled (no artifacts dir)"}
            from rsi_v2.exit_ledger import startup_reconcile
            ctx_by_pos: dict[str, dict] = {}
            for _pid, _sid in list(self._position_id_to_signal_id.items()):
                _tracked = self._open_positions.get(_sid)
                if not isinstance(_tracked, dict):
                    continue
                _order = _tracked.get("order")
                _sig = getattr(_order, "signal", None)
                if _sig is None:
                    continue
                _meta = getattr(_sig, "metadata", None)
                ctx_by_pos[str(_pid)] = {
                    "entry_ts": getattr(_sig, "timestamp", None),
                    "entry_price": (
                        float(getattr(_sig, "entry_price", 0.0) or 0.0) or None
                    ),
                    "sl_price": (
                        float(getattr(_sig, "stop_loss", 0.0) or 0.0) or None
                    ),
                    "tp_price": (
                        float(getattr(_sig, "take_profit", 0.0) or 0.0) or None
                    ),
                    "risk_amount": _tracked.get("risk_amount"),
                    "symbol": str(getattr(_sig, "symbol", "unknown")),
                    "direction": str(getattr(_sig, "direction", "")) or None,
                    "strategy": str(getattr(_sig, "strategy_id", None)),
                    "timeframe": (
                        str(_meta.get("timeframe", "unknown"))
                        if isinstance(_meta, dict) else "unknown"
                    ),
                    "lots": float(getattr(_order, "lots", 0.0) or 0.0) or None,
                    # Keep the join key inside the context as provenance,
                    # rather than relying only on the outer mapping key.
                    "position_id": str(_pid),
                }
            # Card 1eb3a391: enrich the entry context from the DURABLE
            # position-context store (``blend_position_context.jsonl``).
            # The in-memory maps only know positions opened in THIS session —
            # an exit that happened while the roster was down has no
            # in-memory entry, so the tracked risk denominator (and with it
            # ``outcome_r``) would be missing. The durable store is the
            # surviving source of entry price / SL / TP / risk per
            # position_id. In-memory values WIN (they are fresher); the
            # durable store only fills gaps.
            try:
                for _pid, _rec in self._get_position_context_store().items():
                    if not isinstance(_rec, dict):
                        continue
                    _existing = ctx_by_pos.get(_pid)
                    if _existing is None:
                        _record_pid = _rec.get("position_id")
                        _provenance_ok = (
                            _record_pid in (None, "", 0, "0")
                            or str(_record_pid) == str(_pid)
                        )
                        ctx_by_pos[_pid] = {
                            "entry_ts": _rec.get("entry_ts"),
                            "entry_price": _rec.get("entry_price"),
                            "sl_price": _rec.get("sl_price"),
                            "tp_price": _rec.get("tp_price"),
                            "risk_amount": (
                                _rec.get("risk_amount") if _provenance_ok else None
                            ),
                            **({} if _provenance_ok else {
                                "risk_amount_position_id": _record_pid,
                            }),
                            "symbol": _rec.get("symbol"),
                            "direction": _rec.get("direction"),
                            "strategy": _rec.get("strategy"),
                            "timeframe": _rec.get("timeframe") or "unknown",
                            "lots": _rec.get("lots"),
                            "position_id": str(_rec.get("position_id", _pid)),
                        }
                        continue
                    for _key in (
                        "entry_ts", "entry_price", "sl_price", "tp_price",
                        "risk_amount", "symbol", "direction", "strategy",
                        "timeframe", "lots", "position_id",
                    ):
                        if _existing.get(_key) in (None, ""):
                            _value = _rec.get(_key)
                            if _value not in (None, ""):
                                _existing[_key] = _value
            except Exception as exc:  # noqa: BLE001 — ledger-only, never fatal
                logger.error(
                    "exit-ledger startup reconcile: durable position-context "
                    "enrichment failed (non-fatal): %r", exc,
                )
            return startup_reconcile(
                deals,
                emitter=emitter,
                entry_ctx_by_position=ctx_by_pos,
                manual_position_ids=set(manual_position_ids or ()),
                broker_open_positions=broker_open_positions,
            )
        except Exception as exc:  # noqa: BLE001 — ledger-only, never fatal
            logger.error("exit-ledger startup reconcile failed (non-fatal): %r", exc)
            return {"reconcile_error": repr(exc)}

    def notify_late_fill(self, *, order_id: str, symbol: str, direction=None,
                         entry_ts=None, strategy=None, position_id=None,
                         entry_price=None, sl_price=None, tp_price=None,
                         strategy_sl_price=None, strategy_tp_price=None,
                         risk_amount=None, lots=None, timeframe="unknown") -> bool:
        """Emission-only fill row for LATE fills (card 568cdccf).

        Late fills resolve inside the cTrader adapter's callback path and
        may never reach :meth:`register_position_mapping` (the B1a fill-row
        hook) when the verdict message drops the cTrader positionId — the
        dominant fill mode after the non-blocking IPC fix. The engine calls
        this on every late FILLED verdict; exactly-once is preserved by the
        emitter's key set:

        * position_id available → row_key ``<position_id>`` — the SAME key
          the mapping hook uses, so whichever path lands first writes the
          single row and the other is a duplicate skip;
        * position_id dropped → row_key ``late:<order_id>`` (order identity;
          no mapping hook fires in that case).

        EMISSION-ONLY by contract: this never gates or changes SL/TP attach
        or any order flow (order-level SL/TP already protects late-fill
        positions). No-op (returns False) when emission is disabled;
        failures are LOUD (ERROR + dropped_rows) and never raise.
        """
        emitter = self._get_live_emitter()
        if emitter is None:
            return False
        try:
            if position_id is not None:
                # Card 54a2457e: durable upsert — the late-fill path is the
                # dominant live fill mode and carries the full entry context.
                # Card 1eb3a391: resolve the risk denominator BEFORE the
                # durable write — the write would otherwise overwrite a known
                # risk_amount with the incoming None.
                risk_amount = self._resolve_risk_amount(position_id, risk_amount)
                self.record_position_context(
                    position_id, symbol=symbol, strategy=strategy,
                    timeframe=timeframe, direction=direction,
                    entry_ts=entry_ts, entry_price=entry_price,
                    sl_price=sl_price, tp_price=tp_price,
                    risk_amount=risk_amount, lots=lots,
                )
                # Card 1eb3a391: the tracked risk denominator must reach
                # the FILL row — without it ``outcome_r`` is structurally
                # unreachable on the matching close row. In-memory wins;
                # the durable position-context store gap-fills.
                row_key = str(position_id)
                trade_id = f"live/{position_id}"
                # Card 06e90a1a key convergence: when the id propagated (this
                # card) the row keys on the position, but a row for the SAME
                # fill may already exist under the order-key form written by
                # the 568cdccf build — retire both directions via the alias.
                alias_row_key = f"late:{order_id}" if order_id else None
            else:
                row_key = f"late:{order_id}"
                trade_id = f"live/order/{order_id}"
                alias_row_key = None
            emitted = emitter.emit_fill(
                row_key=row_key,
                trade_id=trade_id,
                symbol=symbol,
                direction=direction,
                entry_ts=entry_ts,
                entry_price=entry_price,
                sl_price=sl_price,
                tp_price=tp_price,
                strategy=strategy,
                # Card 87a0d80a r2: pre-relocation STRATEGY targets ride
                # alongside the wire values on the fill row (None when the
                # caller has no signal context — legacy seams stay valid).
                strategy_sl_price=strategy_sl_price,
                strategy_tp_price=strategy_tp_price,
                timeframe=timeframe,
                risk_amount=risk_amount,
                lots=lots,
                order_id=str(order_id),
                position_id=position_id,
                sizing_meta=self._entry_sizing_meta(
                    risk_amount=risk_amount, lots=lots, symbol=symbol,
                ),
                alias_row_key=alias_row_key,
            )
            logger.info(
                "RSI v2 late-fill emission: order=%s position=%s emitted=%s",
                order_id,
                position_id,
                emitted,
            )
            return emitted
        except Exception as exc:  # noqa: BLE001 — never into the trading path
            logger.error("RSI v2 late-fill emission hook failed (non-fatal): %r", exc)
            return False

    def start(self) -> None:
        """Initialize all components, restore state, start logging."""
        self._persistence.restore(self._sizer)
        self._balance = self._sizer.account_balance
        self._orchestrator.update_balance(self._balance)
        logger.info(
            "BlendForwardTestRunner started — balance=$%.2f",
            self._balance,
        )

    # ── Broker reconciliation (card 0e0338d4) ─────────────────────────

    def reconcile_with_broker(self, broker_positions) -> dict:
        """Nuke-and-rebuild sizer ``_open_positions`` from broker truth.

        Fixes the phantom-positions bug where the sizer reported
        ``positions_carried=16`` while cTrader only had 4 actual fills.
        Delegates to :meth:`SLPositionSizer.reconcile_with_broker`.

        Accepts any iterable of position-like objects (the engine
        passes the list returned by ``OpenApiSpotFeed.reconcile()``).

        Returns the reconciliation result dict (before/after counts,
        divergence flag, etc). Callers (launch script) log it and may
        use it for health endpoints.
        """
        result = self._sizer.reconcile_with_broker(broker_positions)
        # Mirror the new open_risk into the orchestrator's view of the
        # account — the sizer is the source of truth for open_risk, so
        # any downstream consumer that caches the old value must refresh.
        try:
            self._orchestrator.update_balance(self._sizer.account_balance)
        except Exception as exc:  # pragma: no cover — defensive
            logger.debug(
                "reconcile_with_broker: orchestrator.update_balance failed (non-fatal): %s",
                exc,
            )
        return result

    # ── Startup rehydration (card 25059e0b-fbd0-4fb7-a71d-80ce0c480227) ──

    def rehydrate_open_positions(self, broker_positions) -> dict:
        """Rebuild blend-side tracking for pre-restart OPEN positions.

        ``start()`` restores only the sizer via persistence; the blend
        runner's own ``_open_positions`` and position→signal maps come up
        empty after a restart, so ladder-close paths have nothing to
        pop. This pass runs once after the broker feed attaches and the
        engine's preflight ``reconcile()`` has seeded the sizer with
        ``seeded_{position_id}`` keys.

        Contract (card 25059e0b):
        - READ-ONLY: accepts broker positions already fetched via the
          sanctioned read-only reconcile IPC; never opens a session and
          never sends a write-order IPC.
        - IDEMPOTENT: re-running must not double-register. Entries are
          keyed ``seeded_{position_id}`` (same identity the sizer's
          ``reconcile_with_broker`` rebuild uses, so risk accounting
          composes instead of colliding); positions already mapped
          (live-fill managed) are skipped.
        - NON-FATAL: per-position failures are logged and counted; a
          missing/empty broker list is a clean no-op.

        Returns ``{"rebuilt": int, "skipped": int, "errors": int}``.
        """
        rebuilt = 0
        skipped = 0
        errors = 0
        try:
            sizer_snapshot = self._sizer.open_positions
        except AttributeError:
            sizer_snapshot = {}
        if not isinstance(sizer_snapshot, dict):
            sizer_snapshot = {}
        for pos in list(broker_positions or []):
            try:
                position_id = getattr(pos, "position_id", None)
                if position_id is None or str(position_id) == "":
                    errors += 1
                    logger.warning(
                        "rehydrate_open_positions: skipping position with no id: %r",
                        pos,
                    )
                    continue
                pid = str(position_id)
                signal_id = "seeded_" + pid
                if (
                    signal_id in self._open_positions
                    or pid in self._position_id_to_signal_id
                ):
                    skipped += 1
                    continue
                risk_amount = float(sizer_snapshot.get(signal_id, 0.0) or 0.0)
                self._open_positions[signal_id] = {
                    "order": None,
                    "risk_amount": risk_amount,
                    "rehydrated": True,
                }
                self._signal_id_to_position_id[signal_id] = pid
                self._position_id_to_signal_id[pid] = signal_id
                self._mapped_signal_ids.add(signal_id)
                # Card 54a2457e: persist whatever entry context the broker
                # position carries so post-restart closes join durably.
                self.record_position_context(
                    pid,
                    symbol=getattr(pos, "symbol", None),
                    entry_price=(
                        getattr(pos, "entry_price", None)
                        or getattr(pos, "average_price", None)
                    ),
                    sl_price=getattr(pos, "stop_loss", None),
                    tp_price=getattr(pos, "take_profit", None),
                    risk_amount=risk_amount or None,
                )
                rebuilt += 1
            except Exception:  # noqa: BLE001 — rehydration must never kill startup
                errors += 1
                logger.exception(
                    "rehydrate_open_positions: failed for %r (non-fatal)",
                    getattr(pos, "position_id", pos),
                )
        if rebuilt or skipped or errors:
            logger.info(
                "rehydrate_open_positions: rebuilt=%d skipped=%d errors=%d",
                rebuilt,
                skipped,
                errors,
            )
        return {"rebuilt": rebuilt, "skipped": skipped, "errors": errors}

    # ── Durable position-context join (card 54a2457e) ─────────────────

    def _get_position_context_store(self) -> dict[str, dict]:
        """Load (once) and return the durable position-context map.

        Append-only JSONL: the LAST record per position_id wins (upsert
        semantics — re-registration overwrites, never duplicates).
        Per-line corrupt JSON is skipped LOUDLY; an unreadable/corrupt
        store yields an empty map so the close path falls back to the
        pre-card behavior (rehydration / in-memory context) and NEVER
        crashes the close.
        """
        if getattr(self, "_position_context_loaded", False):
            return self._position_context or {}
        self._position_context_loaded = True
        store: dict[str, dict] = {}
        path = getattr(self, "_position_context_path", None)
        if not path:
            self._position_context = store
            return store
        try:
            p = Path(path)
            if p.exists():
                with p.open("r", encoding="utf-8") as fh:
                    for line_no, line in enumerate(fh, 1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            logger.warning(
                                "position context store: corrupt JSON at "
                                "%s:%d — line skipped (store still usable)",
                                path, line_no,
                            )
                            continue
                        pid = rec.get("position_id") if isinstance(rec, dict) else None
                        if pid is None:
                            continue
                        store[str(pid)] = rec
        except OSError as exc:
            logger.warning(
                "position context store unreadable (%s): %r — closes fall "
                "back to in-memory/rehydrated context", path, exc,
            )
            store = {}
        self._position_context = store
        return store

    def _resolve_risk_amount(self, position_id, risk_amount: Any) -> float | None:
        """Resolve the tracked risk denominator for ONE position (card 1eb3a391).

        Order of evidence (most-trusted first):
          1. the IN-MEMORY tracked risk (the caller's own value — the live
             engine sized the order and knows its risk);
          2. the DURABLE position-context store
             (``blend_position_context.jsonl``) as a GAP-FILLER — a fill
             that happened while the roster was down (or before the
             in-memory tracker existed) still has its entry context there,
             and without the risk denominator ``outcome_r`` is structurally
             unreachable;
          3. ``None`` — honestly unknown, never a fabricated 0.0.

        Returns a positive float or ``None``.
        """
        try:
            if risk_amount is not None:
                val = float(risk_amount)
                if val > 0:
                    return val
        except (TypeError, ValueError):
            pass
        if position_id in (None, "", 0, "0"):
            return None
        try:
            rec = self.lookup_entry_context(position_id)
        except Exception:  # noqa: BLE001 — never into the trading path
            logger.exception(
                "risk-amount resolution: durable context lookup failed "
                "(non-fatal) for position_id=%r", position_id,
            )
            return None
        if not isinstance(rec, dict):
            return None
        try:
            val = float(rec.get("risk_amount"))
        except (TypeError, ValueError):
            return None
        return val if val > 0 else None

    def record_position_context(
        self, position_id, *, symbol=None, strategy=None,
        timeframe="unknown", direction=None, entry_ts=None,
        entry_price=None, sl_price=None, tp_price=None,
        risk_amount=None, lots=None,
    ) -> bool:
        """Durably upsert the entry context for ONE position_id (card 54a2457e).

        Idempotent by contract: re-registering the same position_id
        overwrites the in-memory entry (last-wins on replay) and appends
        one new JSONL record — never a second logical record, never a
        mis-join. The write is a single fsync'd append (O_APPEND), so
        concurrent writers/partial lines stay append-safe (HR43).
        Failures are LOUD and never fatal — this must never block the
        open path it rides on.
        """
        try:
            pid = str(position_id)
            if not pid:
                return False
            rec = {
                "position_id": pid,
                "symbol": str(symbol) if symbol is not None else None,
                "strategy": str(strategy) if strategy is not None else None,
                "timeframe": str(timeframe) if timeframe is not None else "unknown",
                "direction": str(direction) if direction is not None else None,
                "entry_ts": (
                    entry_ts.isoformat()
                    if isinstance(entry_ts, datetime) else entry_ts
                ),
                "entry_price": float(entry_price) if entry_price else None,
                "sl_price": float(sl_price) if sl_price else None,
                "tp_price": float(tp_price) if tp_price else None,
                "risk_amount": float(risk_amount) if risk_amount else None,
                "lots": float(lots) if lots else None,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            }
            store = self._get_position_context_store()
            store[pid] = rec
            path = Path(self._position_context_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(rec, sort_keys=True) + "\n"
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            return True
        except Exception:  # noqa: BLE001 — never into the trading path
            logger.exception(
                "position context record failed for position_id=%r (non-fatal)",
                position_id,
            )
            return False

    def lookup_entry_context(self, position_id) -> dict | None:
        """Return the durable entry context for ONE position_id (or None)."""
        if position_id is None:
            return None
        try:
            return self._get_position_context_store().get(str(position_id))
        except Exception:  # noqa: BLE001 — never into the trading path
            logger.exception("position context lookup failed (non-fatal)")
            return None

    def _record_context_from_signal(self, position_id, sig, order,
                                    risk_amount=None) -> bool:
        """Best-effort durable record from a tracked signal/order pair."""
        try:
            meta = getattr(sig, "metadata", None)
            return self.record_position_context(
                position_id,
                symbol=getattr(sig, "symbol", None),
                strategy=getattr(sig, "strategy_id", None),
                timeframe=(
                    str(meta.get("timeframe", "unknown"))
                    if isinstance(meta, dict) else "unknown"
                ),
                direction=str(getattr(sig, "direction", "")) or None,
                entry_ts=getattr(sig, "timestamp", None),
                entry_price=float(getattr(sig, "entry_price", 0.0) or 0.0),
                sl_price=float(getattr(sig, "stop_loss", 0.0) or 0.0),
                tp_price=float(getattr(sig, "take_profit", 0.0) or 0.0),
                risk_amount=risk_amount,
                lots=float(getattr(order, "lots", 0.0) or 0.0),
            )
        except Exception:  # noqa: BLE001 — never into the trading path
            logger.exception(
                "position context record (signal path) failed for %r",
                position_id,
            )
            return False

    def _check_daily_reset(self, timestamp: datetime) -> None:
        """Reset daily risk cap on day boundaries.

        Uses the Prague trading date (FTMO spec) — not the timestamp's naive
        date — so that the daily budget rolls over at midnight Europe/Prague
        regardless of which timezone the timestamp is recorded in.
        """
        trading_day = _trading_date(timestamp)
        if self._current_day and trading_day != self._current_day:
            pre_daily = self._sizer._daily_risk_used
            pre_open = self._sizer.open_risk
            positions_carried = len(self._sizer.open_positions)
            self._sizer.reset_daily(cet_date=trading_day)
            logger.info(
                "Daily risk cap reset — new trading day: %s (daily_used=%.2f→0.00, "
                "open_risk=%.2f, positions_carried=%d)",
                trading_day,
                pre_daily,
                pre_open,
                positions_carried,
            )
        self._current_day = trading_day

    def daily_reset(self, now: Optional[datetime] = None) -> None:
        """Public daily reset — safe to call from engine scheduler.

        Logs pre-reset and post-reset values so operators can verify
        the daily counter was zeroed while open positions are carried over.
        Uses the Prague trading date (FTMO spec) so the rollover boundary matches
        :meth:`_check_daily_reset` and ``FTMOGuard``.
        """
        sizer = self._sizer
        pre_daily = sizer._daily_risk_used
        pre_open = sizer.open_risk
        positions_carried = len(sizer.open_positions)
        if now is None:
            now = datetime.now(timezone.utc)
        trading_day = _trading_date(now)
        sizer.reset_daily(cet_date=trading_day)
        self._current_day = trading_day
        logger.info(
            "Daily risk reset: daily_used=%.2f→0.00, open_risk=%.2f, positions_carried=%d, trading_day=%s",
            pre_daily,
            pre_open,
            positions_carried,
            trading_day,
        )

    def make_signal_id(self, signal: OrchestratorTradeSignal) -> str:
        """Build the canonical signal_id used by on_signal() to register
        a position with the sizer.

        Public helper so callers (launcher, engine, scripts) can use
        the SAME identity for cancel/close without duplicating the
        construction pattern.  Previously each caller built the id
        independently and could drift out of sync.
        """
        return signal.strategy_id + "_" + str(signal.timestamp.timestamp())

    def register_strategy(self, strategy) -> None:
        """Register an ISignalStrategy (e.g. TTCXAUUSDStrategy) for evaluation.

        Registered strategies are evaluated on each bar via evaluate_bars().
        When a strategy produces a signal, it is routed through on_signal().
        """
        self._strategies.append(strategy)
        logger.info(
            "Strategy registered: %s",
            getattr(strategy, "name", type(strategy).__name__),
        )

    def evaluate_bars(self, bars: list, latest_bar=None) -> list:
        """Evaluate all registered strategies on the latest bar data.

        Args:
            bars: List of bar objects (must have .time, .open, .high, .low, .close).
            latest_bar: The most recent bar (optional, defaults to bars[-1]).

        Returns:
            List of OrchestratedOrder results for signals that were generated.
        """
        orders = []
        if not self._strategies:
            return orders

        bar = latest_bar or (bars[-1] if bars else None)
        if not bar:
            return orders

        # Phase 4: Update market regime from recent bars
        self.update_regime(bars)

        # PartB-2 (card 9351d23d): fold bars into the per-symbol H1 frame
        # for regime context labeling. Strictly observational, never raises.
        self.observe_bars_for_regime(getattr(bar, "symbol", "XAUUSD"), bars)

        # Build a simple state object that strategies can evaluate
        state = type(
            "BarState",
            (),
            {
                "bars": bars,
                "latest_bar": bar,
                "symbol": getattr(bar, "symbol", "XAUUSD"),
            },
        )()

        for strategy in self._strategies:
            try:
                result = strategy.evaluate(state)
            except Exception as exc:
                logger.warning(
                    "Strategy %s raised during evaluate: %s",
                    getattr(strategy, "name", "?"),
                    exc,
                )
                continue

            if result is None:
                continue

            # Convert strategy result to signal_data dict for on_signal
            signal_data = self._strategy_result_to_dict(result, bar)
            if signal_data is None:
                continue

            strategy_id = getattr(strategy, "name", strategy.__class__.__name__)
            order = self.on_signal(strategy_id, signal_data)
            orders.append(order)

        return orders

    @staticmethod
    def _strategy_result_to_dict(result, bar) -> dict | None:
        """Convert a strategy evaluate() result to a signal_data dict.

        Handles common result types: dict, dataclass, or object with attributes.
        """
        if result is None:
            return None

        # Extract spread from bar (core.types.Bar has spread_pips)
        bar_spread = getattr(bar, "spread_pips", 0.0)

        if isinstance(result, dict):
            # Ensure spread is present; bar value is the fallback
            if "spread" not in result:
                result["spread"] = bar_spread
            return result

        # Try dataclass-style or object attribute access
        as_dict = {}
        for key in (
            "symbol",
            "direction",
            "entry_price",
            "stop_loss",
            "take_profit",
            "confidence",
        ):
            val = getattr(result, key, None)
            if val is not None:
                as_dict[key] = val

        # Fall back to bar values for required fields
        as_dict.setdefault("symbol", getattr(bar, "symbol", "XAUUSD"))
        as_dict.setdefault("direction", getattr(result, "direction", "LONG"))
        as_dict.setdefault("entry_price", getattr(bar, "close", 0.0))
        as_dict.setdefault("stop_loss", getattr(result, "stop_loss", 0.0))
        as_dict.setdefault("take_profit", getattr(result, "take_profit", 0.0))
        as_dict.setdefault("confidence", getattr(result, "confidence", 0.5))

        # Always include spread so downstream gates receive actual data
        as_dict.setdefault("spread", bar_spread)

        if not as_dict.get("entry_price") or not as_dict.get("stop_loss"):
            return None

        return as_dict

    def update_regime(self, bars: list) -> None:
        """Classify current market regime from recent bars (ATR-based heuristic).

        Simple volatility-based detection:
        - Compute recent range (high-low) as proxy for ATR
        - Compare to rolling mean: if current > 2x mean → BREAKDOWN
        - If between 1x and 2x → TRANSITION
        - Below 1x → STABLE
        """
        if len(bars) < 20:
            return  # Not enough data

        recent = bars[-20:]
        ranges = [getattr(b, "high", 0) - getattr(b, "low", 0) for b in recent]
        if not ranges or max(ranges) == 0:
            return

        current_range = ranges[-1]
        avg_range = sum(ranges) / len(ranges)
        if avg_range == 0:
            return

        ratio = current_range / avg_range
        if ratio >= 2.0:
            new_regime = Regime.BREAKDOWN
        elif ratio >= 1.5:
            new_regime = Regime.TRANSITION
        else:
            new_regime = Regime.STABLE

        if new_regime != self._current_regime:
            logger.info(
                "Regime shift: %s → %s (range ratio %.2f)",
                self._current_regime.value,
                new_regime.value,
                ratio,
            )
            self._current_regime = new_regime
            self._regime_history.append((new_regime.value, ratio))

    def on_signal(self, strategy_id: str, signal_data: dict) -> OrchestratedOrder:
        """Handle incoming strategy signal through full pipeline."""
        # Phase 0 forward-test heartbeat (card 9f427c3b AC2): every call
        # to on_signal is a candidate signal — increment the counter at
        # the very top so a thrown exception during processing is captured
        # in the next heartbeat window. Errors here must NEVER block the
        # pipeline; the heartbeat call is best-effort observability.
        try:
            self._get_heartbeat().record_signal_generated()
        except Exception as _hb_exc:  # noqa: BLE001
            logger.warning("Heartbeat counter increment failed (non-fatal): %s", _hb_exc)

        signal = self._adapter.adapt_signal(strategy_id, signal_data)
        self._check_daily_reset(signal.timestamp)
        order = self._orchestrator.process_signal(signal)

        # Mirror the accept/reject decision into the heartbeat counter
        # so the sidecar distinguishes "alive but filtered" from "writer
        # dead" without ever touching the main signal_stats.jsonl file.
        try:
            heartbeat = self._get_heartbeat()
            if order.rejected:
                heartbeat.record_regime_filtered()
            else:
                heartbeat.record_traded()
        except Exception as _hb_exc:  # noqa: BLE001
            logger.warning("Heartbeat counter increment failed (non-fatal): %s", _hb_exc)

        # Try to emit at the end of on_signal so the rolling-window
        # counters include ALL increments for this signal before any
        # heartbeat row is persisted. maybe_emit() is throttle-gated:
        # the first call after construction fires immediately so the
        # heartbeat sidecar reflects "alive" without waiting an hour;
        # subsequent calls inside the throttle window return False
        # without writing.
        try:
            self._get_heartbeat().maybe_emit()
        except Exception as _hb_exc:  # noqa: BLE001
            logger.warning("Heartbeat maybe_emit failed (non-fatal): %s", _hb_exc)

        if not order.rejected:
            # Phase 4: Apply regime-aware exposure multiplier
            exposure_mult = self._regime_thresholds.get_exposure_multiplier(self._current_regime)

            # Phase 4.2: Apply edge-based risk multiplier
            edge_mult = self._edge_tracker.get_risk_multiplier(strategy_id, signal.symbol)

            combined_mult = exposure_mult * edge_mult
            if combined_mult < 1.0:
                order.risk_amount *= combined_mult
                order.lots *= combined_mult
                logger.info(
                    "Regime+edge sizing: %s %.0f%% × %.1f%% = %.0f%% exposure (risk=$%.2f lots=%.4f)",
                    self._current_regime.value,
                    exposure_mult * 100,
                    edge_mult * 100,
                    combined_mult * 100,
                    order.risk_amount,
                    order.lots,
                )
            elif edge_mult > 1.0:
                order.risk_amount *= edge_mult
                order.lots *= edge_mult
                logger.info(
                    "Edge sizing: %.1fx multiplier (high edge, risk=$%.2f lots=%.4f)",
                    edge_mult,
                    order.risk_amount,
                    order.lots,
                )

            # Register position tracking under a unique signal_id
            signal_id = self.make_signal_id(signal)
            self._open_positions[signal_id] = {
                "order": order,
                "risk_amount": order.risk_amount,
            }
            self._sizer.register(signal_id, order.risk_amount)
            self._queue_signal_for_mapping(signal_id)
            logger.info(
                "Order accepted: %s %s %.4f lots risk=$%.2f",
                signal.symbol,
                signal.direction,
                order.lots,
                order.risk_amount,
            )
            # Phase 0 forward-test diagnostics: write the open row to the
            # JSONL signal-stats log. This closes the writer-silence bug
            # that left ``data/signal_stats.jsonl`` untouched in blend mode
            # (the cTrader adapter short-circuits before PaperTrader in
            # blend mode, so without this hook no caller ever invokes
            # ``record_signal``). Failures here are non-fatal — the trade
            # itself is already accepted and registered.
            try:
                recorder = self._get_stats_recorder()
                recorder.record_signal(
                    SignalRecord(
                        signal_id=signal_id,
                        timestamp=signal.timestamp.isoformat() if signal.timestamp else "",
                        strategy=strategy_id,
                        symbol=signal.symbol,
                        direction=str(signal.direction),
                        confidence=float(signal.confidence),
                        rationale_tags=[signal.metadata.get("rationale", "")]
                        if isinstance(signal.metadata, dict)
                        else [],
                        confluence_score=0.0,
                        lots=float(order.lots),
                        entry_price=float(signal.entry_price),
                        sl_price=float(signal.stop_loss),
                        tp_price=float(getattr(signal, "take_profit", 0.0)),
                    )
                )
            except Exception as _stats_exc:  # noqa: BLE001
                logger.warning(
                    "Signal-stats record_signal failed (non-fatal): %s",
                    _stats_exc,
                )
        else:
            logger.info(
                "Order rejected: %s — %s",
                signal.symbol,
                order.rejection_reason,
            )
            # Phase 0 forward-test diagnostics: write the rejection row to
            # the JSONL signal-stats log. Mirrors the rejection branch in
            # ``_execute_signal_live`` so the aggregator's rejection_rate
            # is non-zero whenever the blend runner rejects a signal.
            try:
                recorder = self._get_stats_recorder()
                signal_id = self.make_signal_id(signal)
                recorder.record_rejection(
                    signal_id=signal_id,
                    rejection_reason=str(order.rejection_reason or ""),
                    error_code="",
                )
            except Exception as _stats_exc:  # noqa: BLE001
                logger.warning(
                    "Signal-stats record_rejection failed (non-fatal): %s",
                    _stats_exc,
                )

            # RSI v2 B1a (card 3a4b6f1a): rejection verdict → tft_trade_v1
            # artifact row (verdict_source=live; the v1 book keeps its own
            # row above — compatibility by design). Fire-and-forget: LOUD
            # on failure, never fatal.
            try:
                _emitter = self._get_live_emitter()
                if _emitter is not None:
                    _rejection_signal_id = self.make_signal_id(signal)
                    _emitter.emit_rejection(
                        row_key=_rejection_signal_id,
                        trade_id=f"live/{_rejection_signal_id}",
                        symbol=signal.symbol,
                        direction=str(signal.direction),
                        entry_ts=signal.timestamp,
                        strategy=strategy_id,
                        timeframe=(
                            str(signal.metadata.get("timeframe", "unknown"))
                            if isinstance(signal.metadata, dict) else "unknown"
                        ),
                        rejection_reason=str(order.rejection_reason or ""),
                    )
            except Exception as _rsi_exc:  # noqa: BLE001
                logger.error(
                    "RSI v2 live emission hook failed (non-fatal): %r", _rsi_exc,
                )

        return order

    def cancel_risk(self, signal_id: str, risk_amount: float) -> None:
        """Free risk budget when a sized order is rejected downstream."""
        resolved_signal_id = self._resolve_registered_signal_id(signal_id)
        self._forget_signal_mapping(resolved_signal_id)
        self._sizer.cancel(resolved_signal_id)
        logger.info(
            "Risk cancelled: signal_id=%s risk=$%.2f freed, daily remaining=$%.2f",
            resolved_signal_id,
            risk_amount,
            self._sizer.daily_risk_remaining,
        )

    def bind_paper_trader(self, paper_trader) -> None:
        """Bind the PaperTrader used by the blend execution path.

        The normal engine creates the PaperTrader after the runner, so this
        optional binding keeps the mapping boundary usable for tests and for
        callers that construct the runner in a different order.
        """
        self._paper_trader = paper_trader

    def _queue_signal_for_mapping(self, signal_id: str) -> None:
        """Queue one accepted signal whose execution identity is not known yet."""
        if signal_id in self._mapped_signal_ids or signal_id in self._unmapped_signal_ids:
            return
        self._unmapped_signal_ids.append(signal_id)

    def _forget_signal_mapping(self, signal_id: str) -> None:
        """Remove one signal's execution mapping after cancel/close."""
        self._mapped_signal_ids.discard(signal_id)
        self._signal_id_to_position_id.pop(signal_id, None)
        try:
            self._unmapped_signal_ids.remove(signal_id)
        except ValueError:
            pass

    def _resolve_registered_signal_id(self, signal_id: str) -> str:
        """Resolve a display/default alias to its registered canonical ID.

        The launcher may pass the strategy display name (for example,
        ``"TTC XAUUSD M15_<timestamp>"``) to ``cancel_risk``.  The blend
        runner stores the normalized ID, so a close or cancel must perform the
        same identity repair at its boundary instead of leaking risk.
        """
        identity = str(signal_id)
        if identity in self._open_positions:
            return identity
        try:
            sizer_open = self._sizer.open_positions
        except AttributeError:
            return identity
        if isinstance(sizer_open, dict) and identity in sizer_open:
            return identity
        try:
            requested_timestamp = float(identity.rsplit("_", 1)[-1])
        except (TypeError, ValueError):
            return identity

        matches: list[str] = []
        for candidate in self._unmapped_signal_ids:
            if not isinstance(sizer_open, dict) or candidate not in sizer_open:
                continue
            try:
                candidate_timestamp = float(candidate.rsplit("_", 1)[-1])
            except (TypeError, ValueError):
                continue
            if abs(candidate_timestamp - requested_timestamp) <= 1.0:
                matches.append(candidate)
        if len(matches) == 1:
            return matches[0]
        return identity

    def _resolve_unmapped_signal_id(self) -> str | None:
        """Return the oldest accepted signal that can back a synthetic ID.

        Paper-mode callbacks have historically carried a default timestamp
        identity, while the sizer uses the blend runner's canonical signal ID.
        Keep the resolution deterministic and prefer a signal that is still
        reserved in the sizer, so cancelled/rejected orders cannot be mapped.
        """
        pending = [sid for sid in self._unmapped_signal_ids if sid in self._open_positions]
        if not pending:
            return None

        try:
            sizer_open = self._sizer.open_positions
        except AttributeError:
            sizer_open = {}
        if isinstance(sizer_open, dict) and sizer_open:
            for signal_id in pending:
                if signal_id in sizer_open and signal_id not in self._mapped_signal_ids:
                    return signal_id
        if len(pending) == 1 and not sizer_open:
            return pending[0]
        return None

    def _bind_position_mapping(self, position_id: str, signal_id: str) -> None:
        """Persist both directions of a resolved position/signal mapping."""
        old_position_id = self._signal_id_to_position_id.get(signal_id)
        if old_position_id is not None and old_position_id != position_id:
            self._position_id_to_signal_id.pop(old_position_id, None)
        self._position_id_to_signal_id[position_id] = signal_id
        self._signal_id_to_position_id[signal_id] = position_id
        self._mapped_signal_ids.add(signal_id)
        try:
            self._unmapped_signal_ids.remove(signal_id)
        except ValueError:
            pass

    @staticmethod
    def _resolve_mirror_direction(
        signal,
        TradeDirectionCls,
        SignalDirectionCls,
    ):
        """Map an orchestrator signal's direction to a TradeDirection.

        The orchestrator's ``OrchestratorTradeSignal.direction`` is the
        uppercase string ``"LONG"`` or ``"SHORT"`` (see
        ``strategy_adapter.adapt_signal``).  Older adapters also emit the
        ``signal_validator.Direction`` enum.  A blind
        ``str(signal.direction).upper()`` round-trip into ``TradeDirection``
        always raised ``ValueError`` because ``TradeDirection`` is a
        ``StrEnum`` with lowercase values (``"long"``/``"short"``); the
        previous fallback silently coerced every SHORT into LONG, reversing
        the order-manager's SL/TP semantics and the eventual PnL sign.

        Returns the matching ``TradeDirection`` member, or ``None`` when the
        direction cannot be interpreted (callers must then skip the mirror).
        """
        raw = getattr(signal, "direction", None)
        if raw is None:
            return None
        # Direct TradeDirection (e.g. tests that pass the enum in directly).
        if isinstance(raw, TradeDirectionCls):
            if raw == TradeDirectionCls.NEUTRAL:
                return None
            return raw
        # signal_validator.Direction enum — compare by enum identity.
        if isinstance(raw, SignalDirectionCls):
            if raw == SignalDirectionCls.SHORT:
                return TradeDirectionCls.SHORT
            if raw == SignalDirectionCls.LONG:
                return TradeDirectionCls.LONG
            return None
        # String form — uppercase or lowercase, possibly with surrounding
        # whitespace.  Anything else is treated as unparseable.
        if isinstance(raw, str):
            normalized = raw.strip().upper()
            if normalized in {"LONG", "BUY"}:
                return TradeDirectionCls.LONG
            if normalized in {"SHORT", "SELL"}:
                return TradeDirectionCls.SHORT
            return None
        return None

    def _mirror_position_to_order_manager(self, position_id: str, signal_id: str) -> None:
        """Mirror a blend-accepted order when the paper position is absent.

        PaperTrader normally creates the Position before its callback reaches
        this method.  The defensive branch preserves the established
        close-on-SL/TP behavior for alternate construction orders and keeps
        the order-manager state in the same shape as a normal paper fill.
        """
        paper_trader = self._paper_trader
        if paper_trader is None:
            return
        order_manager = getattr(paper_trader, "_order_manager", None)
        positions = getattr(order_manager, "_positions", None)
        if not isinstance(positions, dict) or position_id in positions:
            return

        tracked = self._open_positions.get(signal_id)
        if not isinstance(tracked, dict):
            return
        order = tracked.get("order")
        signal = getattr(order, "signal", None)
        if order is None or signal is None:
            return

        from adapters.ctrader.models import Position, TradeDirection
        from signal_validator import Direction as SignalDirection

        direction = self._resolve_mirror_direction(signal, TradeDirection, SignalDirection)
        if direction is None:
            logger.warning(
                "Mirrored blend position %s has unparseable direction=%r; "
                "skipping order-manager mirror to avoid reversed SL/TP semantics",
                position_id,
                getattr(signal, "direction", None),
            )
            return

        volume = float(getattr(order, "lots", 0.0) or 0.0)
        entry_price = float(getattr(signal, "entry_price", 0.0) or 0.0)
        if volume <= 0 or entry_price <= 0:
            return

        position = Position(
            position_id=position_id,
            symbol=str(signal.symbol),
            direction=direction,
            volume=volume,
            entry_price=entry_price,
            current_price=entry_price,
            stop_loss=getattr(signal, "stop_loss", None),
            take_profit=getattr(signal, "take_profit", None),
        )
        lock = getattr(order_manager, "_lock", None)
        if lock is None:
            positions[position_id] = position
        else:
            with lock:
                positions[position_id] = position
        logger.info(
            "Mirrored blend position %s to PaperTrader order manager for signal_id=%s",
            position_id,
            signal_id,
        )

    def register_position_mapping(
        self,
        position_id: str,
        signal_id: str,
        paper_trader=None,
        wire_sl_price: float | None = None,
        wire_tp_price: float | None = None,
    ) -> None:
        """Map an execution position to its canonical blend signal ID.

        The callback may supply a synthetic/default identity (for example, a
        paper ``CTraderTradeSignal`` timestamp created after the blend signal).
        In that case, resolve the oldest still-open accepted blend order before
        recording the position mapping.  ``paper_trader`` is used only to restore a missing order-manager
        Position; existing fills are never overwritten.

        ``wire_sl_price``/``wire_tp_price`` (card 87a0d80a r2): the inline
        SL/TP the broker actually received from ``new_order`` (incl. the
        ladder far-TP relocation). When threaded, the emitted fill row
        records ``sl_price``/``tp_price`` = wire and
        ``strategy_sl_price``/``strategy_tp_price`` = the signal's
        pre-relocation targets; without them the row falls back to the
        signal values (legacy seams).
        """
        if paper_trader is not None:
            self.bind_paper_trader(paper_trader)

        raw_signal_id = str(signal_id)
        resolved_signal_id = raw_signal_id
        if raw_signal_id not in self._open_positions:
            resolved_signal_id = self._resolve_unmapped_signal_id()
        if resolved_signal_id is None:
            logger.warning(
                "Could not resolve blend signal_id for position_id=%s; callback_identity=%s",
                position_id,
                raw_signal_id,
            )
            self._position_id_to_signal_id[position_id] = raw_signal_id
            return

        self._bind_position_mapping(position_id, resolved_signal_id)
        self._mirror_position_to_order_manager(position_id, resolved_signal_id)

        # RSI v2 B1a (card 3a4b6f1a): the position-fill resolution point —
        # emit the FILL-verdict row keyed by broker position_id (exactly-once
        # across restart re-observations, enforced by the emitter). Without
        # tracked blend-order context there is no honest row to write:
        # LOUD warning, no emission.
        try:
            _emitter = self._get_live_emitter()
            if _emitter is not None:
                _tracked = self._open_positions.get(resolved_signal_id)
                _order = _tracked.get("order") if isinstance(_tracked, dict) else None
                # mypy narrowing: _tracked is dict|None; resolve risk inside its
                # own isinstance-guarded ternary (same idiom as _order above) —
                # a later _tracked.get would be a NEW union-attr finding on this
                # order-path-adjacent file (Rin r1 M-1).
                _risk_amount = (
                    float(_tracked.get("risk_amount", 0.0) or 0.0)
                    if isinstance(_tracked, dict) else 0.0
                )
                # Card 1eb3a391: gap-fill the tracked risk from the DURABLE
                # position-context store when the in-memory tracker has no
                # risk for this position (fill resolved after a restart).
                _risk_amount = self._resolve_risk_amount(
                    position_id, _risk_amount,
                ) or 0.0
                if _order is not None and getattr(_order, "signal", None) is not None:
                    _sig = _order.signal
                    _emitter.emit_fill(
                        row_key=str(position_id),
                        trade_id=f"live/{position_id}",
                        symbol=str(_sig.symbol),
                        direction=str(_sig.direction),
                        entry_ts=getattr(_sig, "timestamp", None),
                        entry_price=float(getattr(_sig, "entry_price", 0.0) or 0.0),
                        # Card 87a0d80a r2: the row records the WIRE SL/TP
                        # when threaded (fallback: signal values — note the
                        # old ``take_profit`` attr never existed on
                        # CTraderTradeSignal, so the legacy tp fallback was
                        # a silent 0.0; use take_profit_1 explicitly).
                        sl_price=(
                            float(wire_sl_price) if wire_sl_price is not None
                            else float(getattr(_sig, "stop_loss", 0.0) or 0.0)
                        ),
                        tp_price=(
                            float(wire_tp_price) if wire_tp_price is not None
                            else float(getattr(_sig, "take_profit_1", 0.0) or 0.0)
                        ),
                        strategy_sl_price=float(
                            getattr(_sig, "stop_loss", 0.0) or 0.0
                        ),
                        strategy_tp_price=float(
                            getattr(_sig, "take_profit_1", 0.0) or 0.0
                        ),
                        strategy=str(getattr(_sig, "strategy_id", None)),
                        timeframe=(
                            str(_sig.metadata.get("timeframe", "unknown"))
                            if isinstance(getattr(_sig, "metadata", None), dict)
                            else "unknown"
                        ),
                        risk_amount=_risk_amount,
                        lots=float(getattr(_order, "lots", 0.0) or 0.0),
                        sizing_meta=self._entry_sizing_meta(
                            risk_amount=_risk_amount,
                            lots=float(getattr(_order, "lots", 0.0) or 0.0),
                            symbol=str(_sig.symbol),
                        ),
                    )
                    # Card 54a2457e: durable upsert of the entry context so
                    # a post-restart close can still resolve symbol/cell/
                    # entry/SL/TP/risk. Non-fatal by contract.
                    self._record_context_from_signal(
                        position_id, _sig, _order, risk_amount=_risk_amount,
                    )
                else:
                    logger.warning(
                        "RSI v2 live emission: fill for position_id=%s has no "
                        "tracked blend order context — fill row skipped (LOUD)",
                        position_id,
                    )
        except Exception as _rsi_exc:  # noqa: BLE001
            logger.error("RSI v2 live emission hook failed (non-fatal): %r", _rsi_exc)

    def on_fill(self, order_id: str, fill_price: float, pnl: float | None, *,
                position_id: str | None = None,
                exit_reason_hint: str | None = None) -> None:
        """Handle position fill/close — update sizer state and persist.

        Args:
            order_id: The signal_id used when registering the position
                      (``strategy_id + "_" + timestamp``).
            fill_price: Closing price (used for logging only).
            pnl: Realized PnL from the close. ``None`` = realized PnL not
                known (card df83a7e6: broker-side SL/TP closes expose no
                deal PnL on the IPC wire) — the sizer releases the slot
                with the 0.0 convention while the RSI v2 close row stays
                honestly outcome-less (outcome_r=None), never a fabricated
                0.0-R.
            position_id: Broker position identity when the caller already
                resolved it (card 568cdccf: ``close_position`` passes the
                id it popped from the mapping, because the reverse scan in
                the close hook cannot recover it after the pop). Best-effort
                extra on the RSI v2 close row; never required. When
                present, the close row keys ``close:<position_id>`` (card
                df83a7e6 row_key contract, mirroring the fill-side
                position-keyed dedup form).
            exit_reason_hint: Card eb8063b8 — the caller's exit-reason
                evidence (``manual`` for roster/operator-requested closes).
                Used when tracked SL/TP context cannot classify; the row
                never fabricates a reason from pnl sign alone.
        """
        order_id = self._resolve_registered_signal_id(order_id)
        pos = self._open_positions.pop(order_id, None)
        # Sizer needs a float (breaker/daily-used arithmetic); the LEDGER
        # keeps the honest None (card df83a7e6).
        pnl_f = float(pnl) if pnl is not None else 0.0

        try:
            self._sizer.close(order_id, pnl_f)
        except KeyError:
            if pos is not None:
                # Restore the popped entry so a retry can find it
                self._open_positions[order_id] = pos
            else:
                # Card df83a7e6: UNMAPPED live close (engine restart gap, or
                # a position opened before the fix deployed). Sizer safety:
                # released-or-absent — nothing to release, never a negative
                # mutation. The position-linked close row still lands ONCE
                # (degraded attribution), so the ledger records the close.
                self._emit_live_close_row(
                    order_id=order_id, pnl=pnl, pos=None, position_id=position_id,
                    fill_price=fill_price, exit_reason_hint=exit_reason_hint,
                )
            logger.warning("on_fill: signal_id %s not registered in sizer", order_id)
            return

        # The close completed, so release the execution mapping only after
        # sizer.close() succeeds. A retry can then use the restored runner entry.
        self._forget_signal_mapping(order_id)

        self._balance = self._sizer.account_balance
        self._orchestrator.update_balance(self._balance)

        # Rehydrated positions intentionally carry no live order object.  The
        # close must still finish after the sizer release; dereferencing
        # ``pos["order"].signal`` here used to raise and skip the exit row.
        _order = pos.get("order") if isinstance(pos, dict) else None
        _signal = getattr(_order, "signal", None)
        _ctx = None
        if _signal is None and position_id is not None:
            _ctx = self.lookup_entry_context(position_id)
        symbol = (
            getattr(_signal, "symbol", None)
            or (_ctx.get("symbol") if _ctx else None)
            or "unknown"
        )
        strategy_id = (
            getattr(_signal, "strategy_id", None)
            or (_ctx.get("strategy") if _ctx else None)
            or "unknown"
        )
        risk_amount = pos["risk_amount"] if pos else 0.0
        logger.info(
            "Position closed: signal_id=%s symbol=%s pnl=%s open_risk=%.2f",
            order_id,
            symbol,
            ("%.2f" % pnl) if pnl is not None else "unknown",
            self._sizer.open_risk,
        )

        # Phase 4.2: Record edge telemetry
        if strategy_id != "unknown" and risk_amount > 0 and pnl is not None:
            self._edge_tracker.record_close(
                strategy_id=strategy_id,
                symbol=symbol,
                risk_amount=risk_amount,
                pnl=pnl,
                signal_id=order_id,
            )

        # Phase 0 forward-test diagnostics: write the close row to the
        # JSONL signal-stats log so the aggregator's hit_rate, avg_pips,
        # and avg_time_to_close have outcome data to consume. Mirrors
        # ``PaperTrader.close_position``. Failures are non-fatal — the
        # sizer + telemetry update is already done by this point.
        try:
            recorder = self._get_stats_recorder()
            # Card df83a7e6: an outcome verdict needs a REALIZED pnl — an
            # unknown-pnl close (broker-side SL/TP seam) records nothing
            # rather than a fabricated sl_hit/tp_hit label.
            if pnl is not None:
                outcome = "tp_hit" if pnl > 0 else "sl_hit"
                # Coarse time_to_close: if the orchestrator metadata carries
                # an opened_at we use it; otherwise emit 0 (the dashboard
                # tolerates 0 and shows it as "unknown").
                opened_at = None
                closed_at = datetime.now(timezone.utc)
                if pos and isinstance(pos.get("order"), OrchestratedOrder):
                    _sig = getattr(pos["order"], "signal", None)
                    if _sig and getattr(_sig, "timestamp", None):
                        opened_at = _sig.timestamp
                time_to_close = 0
                if opened_at is not None:
                    try:
                        time_to_close = max(
                            0,
                            int((closed_at - opened_at).total_seconds()),
                        )
                    except Exception:  # noqa: BLE001
                        time_to_close = 0
                recorder.record_outcome(
                    signal_id=order_id,
                    outcome=outcome,
                    pips=float(pnl),
                    time_to_close=int(time_to_close),
                )
        except Exception as _stats_exc:  # noqa: BLE001
            logger.warning(
                "Signal-stats record_outcome failed (non-fatal): %s",
                _stats_exc,
            )

        # RSI v2 B1a (card 3a4b6f1a): the terminal-close resolution point
        # (adjacent to the v1 record_outcome verdict) — emit the CLOSE-verdict
        # row. Card df83a7e6: the emission itself moved to
        # _emit_live_close_row (shared with the unmapped-close degraded path,
        # and keyed close:<position_id> when the position identity is
        # known). Fire-and-forget: LOUD, never fatal.
        self._emit_live_close_row(
            order_id=order_id, pnl=pnl, pos=pos, position_id=position_id,
            fill_price=fill_price, exit_reason_hint=exit_reason_hint,
        )

        # Persist state after fill
        self._persistence.save(self._sizer)

    def _emit_live_close_row(
        self,
        *,
        order_id: str,
        pnl: float | None,
        pos: dict | None,
        position_id: str | None,
        fill_price: float | None = None,
        exit_reason_hint: str | None = None,
    ) -> None:
        """Emit ONE close-verdict row via the RSI v2 live emitter.

        Card df83a7e6 row_key contract (mirrors the fill-side position-key
        form at notify_late_fill): when the broker position identity is
        known the row keys ``close:<position_id>`` — the emitter's exactly-
        once key set makes redelivered closes a no-op. Without a position
        identity the legacy signal_id key stands (restart-stable).

        Honesty: ``pnl`` passes through UNCOERCED — build_close_row computes
        outcome_r only when BOTH pnl and the tracked risk denominator are
        known; otherwise the row lands honestly outcome-less (the v1 book
        defect "server-side closes never get outcome lines" is fixed
        structurally — a close without a known R is still a recorded
        close). Failures are LOUD and never fatal.
        """
        try:
            _emitter = self._get_live_emitter()
            if _emitter is None:
                return
            _sig = None
            _risk_amount = None
            if pos and isinstance(pos.get("order"), OrchestratedOrder):
                _sig = getattr(pos["order"], "signal", None)
                _risk_amount = float(pos.get("risk_amount", 0.0) or 0.0)
            # position_id FIELD: best-effort reverse scan when the caller did
            # not carry it (pre-existing behavior).
            _position_id = position_id
            if _position_id is None:
                for _pid, _sid in self._position_id_to_signal_id.items():
                    if _sid == order_id:
                        _position_id = _pid
                        break
            # row KEY: strictly the CALLER-SUPPLIED position identity (card
            # df83a7e6) — the reverse scan must not silently re-key legacy
            # emission shapes (a direct on_fill close without an explicit
            # position id keeps its restart-stable signal_id key).
            if position_id:
                _row_key = f"close:{position_id}"
                _trade_id = f"live/{position_id}"
            else:
                _row_key = str(order_id)
                _trade_id = f"live/{order_id}"
            # Card 54a2457e: durable join fallback. When no in-memory signal
            # context survives (pos None / order None after a restart), the
            # entry context comes from the durable position-context store —
            # the close row resolves symbol/cell/entry/SL/TP/risk instead of
            # landing 'unknown'. A missing/corrupt store leaves the honest
            # pre-card shape; it NEVER crashes the close path.
            _ctx = None
            if _sig is None:
                _ctx = self.lookup_entry_context(_position_id)
            if _ctx is not None:
                if _risk_amount is None:
                    _risk_amount = _ctx.get("risk_amount")
                logger.info(
                    "close row joined from durable position context "
                    "(position_id=%s)", _position_id,
                )
            # Card 1eb3a391: the risk DENOMINATOR must reach the close row
            # too — without it ``outcome_r`` can never be computed. In-memory
            # tracked risk wins; the durable position-context store
            # (``blend_position_context.jsonl``) gap-fills a missing one.
            _risk_amount = self._resolve_risk_amount(_position_id, _risk_amount)
            # Card eb8063b8: exit-reason classification from tracked context
            # (manual request flag / SL-TP price match), hint fallback —
            # NEVER pnl-sign guessing alone. With no tracked context and no
            # hint the row stays honestly ``unknown``.
            _entry_price = (
                float(getattr(_sig, "entry_price", 0.0) or 0.0)
                if _sig is not None
                else (_ctx.get("entry_price") if _ctx else None)
            )
            _sl_price = (
                float(getattr(_sig, "stop_loss", 0.0) or 0.0)
                if _sig is not None
                else (_ctx.get("sl_price") if _ctx else None)
            )
            _tp_price = (
                float(getattr(_sig, "take_profit", 0.0) or 0.0)
                if _sig is not None
                else (_ctx.get("tp_price") if _ctx else None)
            )
            # Card 4efc2be8: geometry is evaluated BEFORE the manual flag
            # (a manual short-circuit must never mask a real SL/TP match);
            # a caller that classified BEFORE on_fill (close_position →
            # classify_close_exit_reason) hands in a definite taxonomy hint
            # which is honored when tracked context cannot classify here.
            _hint_val = str(exit_reason_hint or "").strip().lower()
            _ensure_rsi_v2_importable()
            from rsi_v2.exit_ledger import (
                EXIT_REASON_SL,
                EXIT_REASON_TP,
                classify_exit_reason,
            )
            _reason, _reason_basis = classify_exit_reason(
                exit_price=fill_price if fill_price else None,
                entry_price=_entry_price,
                sl_price=_sl_price,
                tp_price=_tp_price,
                manual=False,
                has_close_detail=False,
            )
            if _reason not in (EXIT_REASON_TP, EXIT_REASON_SL):
                if _hint_val == "manual":
                    _reason, _reason_basis = "manual", (
                        "close explicitly requested by the operator/roster "
                        "close path"
                    )
                elif _hint_val and _hint_val != "unknown":
                    # Pre-classified caller context (broker / server-closed /
                    # ladder_rung_N / tp / sl). Card 4efc2be8: honor it —
                    # the close is never silently downgraded to manual.
                    _reason = _hint_val
                    _reason_basis = (
                        "caller-classified close context (card 4efc2be8: "
                        "classified BEFORE on_fill)"
                    )
            # v1-book compatibility (card df83a7e6 lineage): when tracked
            # context classifies nothing, exit_reason passes None so the
            # pnl-sign fallback still yields the coarse tp_hit/sl_hit —
            # the ledger basis records that it was NOT classified.
            _exit_reason = None if _reason == "unknown" else _reason
            # Card 42c968e7 AC3: ladder rung attribution onto the close row
            # (best-effort; a provider failure must never kill emission).
            _ladder_rungs = None
            _provider = getattr(self, "_ladder_attribution_provider", None)
            if _provider is not None and _position_id:
                try:
                    _ladder_rungs = list(_provider(str(_position_id)) or [])
                except Exception as _lad_exc:  # noqa: BLE001
                    logger.warning(
                        "ladder attribution provider failed (non-fatal): %r",
                        _lad_exc,
                    )
                    _ladder_rungs = None
            if not _ladder_rungs:
                # Terminal close: controller state is already popped, so the
                # provider cannot answer — fall back to the engine-forwarded
                # verdict actions (one-shot; consumed-and-cleared on use).
                _ladder_rungs = getattr(self, "_ladder_attribution_override", None)
                self._ladder_attribution_override = None
            if _exit_reason is None:
                _reason_basis = (
                    "unclassified at the close verdict (no tracked SL/TP "
                    "match, no manual hint); exit_reason fell back to the "
                    "pnl-sign heuristic"
                )
            _emitted = _emitter.emit_close(
                row_key=_row_key,
                trade_id=_trade_id,
                symbol=(
                    str(_sig.symbol) if _sig is not None
                    else (_ctx.get("symbol") or "unknown") if _ctx else "unknown"
                ),
                pnl=pnl,
                direction=(
                    str(_sig.direction) if _sig is not None
                    else (_ctx.get("direction") if _ctx else None)
                ),
                entry_ts=(
                    getattr(_sig, "timestamp", None) if _sig is not None
                    else (_ctx.get("entry_ts") if _ctx else None)
                ),
                entry_price=_entry_price,
                sl_price=_sl_price,
                tp_price=_tp_price,
                exit_price=fill_price if fill_price else None,
                strategy=(
                    str(getattr(_sig, "strategy_id", None))
                    if _sig is not None
                    else (_ctx.get("strategy") if _ctx else None)
                ),
                timeframe=(
                    str(_sig.metadata.get("timeframe", "unknown"))
                    if _sig is not None
                    and isinstance(getattr(_sig, "metadata", None), dict)
                    else (
                        (_ctx.get("timeframe") or "unknown")
                        if _ctx else "unknown"
                    )
                ),
                risk_amount=_risk_amount if _risk_amount else None,
                position_id=_position_id,
                exit_reason=_exit_reason,
                extra_fields={
                    **({
                        "ladder_rungs": _ladder_rungs,
                    } if _ladder_rungs else {}),
                    "exit_ledger": {
                        "schema": "ayumi-exit-ledger-v1",
                        "reconciled": False,
                        "exit_reason_basis": _reason_basis,
                        "mfe_r": None,
                        "mfe_r_reason": "not measurable at the live close verdict",
                        "mae_r": None,
                        "mae_r_reason": "not measurable at the live close verdict",
                        "bars_held": None,
                        "bars_held_reason": "not measurable at the live close verdict",
                    },
                },
            )
            if not _emitted:
                logger.info(
                    "RSI v2 live close emission: duplicate skipped "
                    "(exactly-once, row_key=%s)", _row_key,
                )
        except Exception as _rsi_exc:  # noqa: BLE001 — never into the trading path
            logger.error("RSI v2 live emission hook failed (non-fatal): %r", _rsi_exc)

    def close_position(self, position_id: str, pnl: float | None = None, *,
                       exit_price: float | None = None,
                       exit_reason_hint: str | None = None,
                       ladder_rung: int | None = None,
                       has_close_detail: bool = False) -> None:
        """Close a position by its position_id, resolving the signal_id.

        This is the primary close entry point for the engine, which tracks
        positions by their PaperTrader-assigned ``position_id``.  The
        mapping from ``position_id`` to ``signal_id`` is established via
        :meth:`register_position_mapping` when the trade is first opened.

        Falls back to using ``position_id`` directly as the signal_id if
        no mapping exists (backward-compat for tests / direct callers).

        Card df83a7e6: ``pnl=None`` marks a realized-PnL-unknown close
        (broker-side SL/TP seam) — the slot still releases and the close
        row still emits (outcome_r honestly None). ``exit_price`` carries
        the wire-verified close fill price when the delivery source has one.

        Card 4efc2be8: the exit reason is CLASSIFIED HERE, BEFORE on_fill —
        geometry (exit price vs tracked SL/TP), the ladder rung verdict and
        broker close detail are resolved from the still-tracked position
        context. ``exit_reason_hint="manual"`` is accepted ONLY for
        roster/operator-requested closes; anything unknown/ambiguous lands
        ``broker`` — never a silent ``manual``.
        """
        signal_id = self._position_id_to_signal_id.pop(position_id, None)
        if signal_id is None:
            # No mapping registered — fall back to using position_id as-is
            signal_id = position_id

        signal_id = self._resolve_registered_signal_id(signal_id)
        # Card 4efc2be8: classify BEFORE on_fill. The entry is still in
        # _open_positions here (on_fill pops it), so the tracked signal's
        # entry/SL/TP prices are available for geometry classification.
        _tracked = self._open_positions.get(signal_id)
        _sig = None
        if _tracked is not None:
            _sig = getattr(_tracked.get("order"), "signal", None)
        # Card 54a2457e: with no tracked signal (post-restart close) the
        # geometry classification joins the durable entry context instead
        # of classifying blind. Missing context classifies as before.
        _ctx = self.lookup_entry_context(position_id) if _sig is None else None
        _ctx_entry = _ctx.get("entry_price") if _ctx else None
        _ctx_sl = _ctx.get("sl_price") if _ctx else None
        _ctx_tp = _ctx.get("tp_price") if _ctx else None
        _classified_hint, _ = classify_close_exit_reason(
            exit_price=exit_price,
            entry_price=(
                float(getattr(_sig, "entry_price", 0.0) or 0.0)
                if _sig is not None else _ctx_entry
            ),
            sl_price=(
                float(getattr(_sig, "stop_loss", 0.0) or 0.0)
                if _sig is not None else _ctx_sl
            ),
            tp_price=(
                float(getattr(_sig, "take_profit", 0.0) or 0.0)
                if _sig is not None else _ctx_tp
            ),
            ladder_rung=ladder_rung,
            manual=str(exit_reason_hint or "").lower() == "manual",
            has_close_detail=has_close_detail,
        )
        # Card 568cdccf: carry the resolved position identity into on_fill —
        # the mapping entry is already popped here, so on_fill's reverse scan
        # could not recover it for the close row. Card eb8063b8 → card
        # 4efc2be8: a close the roster itself requested is a MANUAL exit in
        # the ledger taxonomy; every broker-side close carries its real
        # classified reason (tp/sl/ladder_rung_N/server-closed/broker).
        self.on_fill(signal_id, fill_price=exit_price or 0.0, pnl=pnl,
                     position_id=str(position_id),
                     exit_reason_hint=_classified_hint)

    def stop(self) -> None:
        """Persist state and shutdown cleanly."""
        self._persistence.save(self._sizer)
        logger.info("BlendForwardTestRunner stopped — balance=$%.2f", self._balance)

    def health_snapshot(self) -> dict:
        """Return a dict of key blend-runner metrics for health reporting.

        Consumed by the launch script's ``write_forward_test_health_json``
        and Hayate's daily audit so downstream readers get a single,
        consistent snapshot rather than reaching into private attrs.

        Keys:
          - open_positions: count of currently-open positions
          - open_risk: total dollar risk across open positions
          - daily_risk_used: risk consumed today
          - daily_risk_remaining: risk budget left today
          - balance: current account balance
          - total_closed: lifetime closed positions (via sizer)
        """
        sizer = self._sizer
        return {
            "open_positions": len(sizer.open_positions),
            "open_risk": round(sizer.open_risk, 2),
            "daily_risk_used": round(sizer._daily_risk_used, 2),
            "daily_risk_remaining": round(sizer.daily_risk_remaining, 2),
            "balance": round(self._balance, 2),
            "total_closed": getattr(sizer, "_total_closed", 0),
        }
