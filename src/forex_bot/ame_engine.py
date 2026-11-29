"""AME engine orchestrator — one process, one cTrader session, N strategies.

Slice A (card d758a7e0-d7bd): skeleton + single-session ownership. Slice B
(card 4a5adf0f): strategy slots + hot enable/disable + the Slice A binding
fixes F0/F1/F4/F5. Strategy slots land with m2/m3 on the same boot order.

Exit-code contract (REQ AME-10, council N4) — this table is the contract:

  0  clean shutdown
  2  HUMAN-REQUIRED — config reject (mode missing / typo / unlisted),
     unreadable credentials, live endpoint under paper/demo.
     systemd RestartPreventExitStatus=2: no restart; a human fixes the box.
  3  TRANSIENT — boot-time session-in-use / ALREADY_LOGGED_IN (retryable
     with backoff, council K5), retryable token refresh, network-class
     faults. systemd restarts with exponential backoff; a token hiccup must
     never become silent permanent downtime.
  1  unexpected internal error — logged with traceback; restartable.

No half-start (REQ AME-10): no hub wiring or slot start happens before
config validation and session acquisition complete.

Session gate (absolute): while legacy pid 34400 holds the account ACCT_SLOT_A
cTrader session, this engine supports ``--mock`` verification only. Any
real acquisition against that account is a contract violation.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import signal
import threading
import time
import uuid
from pathlib import Path

import ame_config_watcher as acw
import ame_control_plane as acp
import ame_execution_gateway as aegw
import ame_journal as ajrn
import ame_kill_switch as akill
import ame_market_hub as amh
import ame_risk as arisk
import ame_session_layer as asl
import ame_slots as aslots
from risk.ftmo_params import FTMO_REFERENCE_ACCOUNT_SIZE
from risk.kill_switch_config import (
    KillSwitchConfigError,
    KillSwitchThresholds,
    load_kill_switch_thresholds,
)

logger = logging.getLogger("ayumi.ame.engine")

#: Repo root derived from THIS file's location (src/forex_bot/ame_engine.py
#: -> parents[2]), never from the CWD. F0/F4: CWD-relative defaults made
#: off-root runs write logs into arbitrary directories and silently skip
#: advisory token validation; anchored defaults are identical on-root and
#: correct + loud off-root.
_REPO_ROOT = Path(__file__).resolve().parents[2]

#: Clean shutdown.
EXIT_OK = 0
#: Unexpected internal error — restartable, logged with traceback.
EXIT_UNEXPECTED = 1
#: Human-required — systemd does NOT restart (RestartPreventExitStatus=2).
EXIT_HUMAN_REQUIRED = 2
#: Transient — systemd restarts with exponential backoff.
EXIT_TRANSIENT = 3


def _default_log_dir() -> Path:
    """Anchored default log/status root: <repo>/logs/ame (REQ AME-9)."""
    return _REPO_ROOT / "logs" / "ame"


def _default_guardrails_path(account_id: int) -> Path:
    """Conventional per-account guardrails path (card c92b27ca):
    ``<repo>/config/engines/<account>/guardrails.yaml``. BOOT-TIME ONLY:
    the kill_switch section feeds KillSwitch construction once at boot;
    there is no hot-apply path (REQ AME-3)."""
    return _REPO_ROOT / "config" / "engines" / str(account_id) / "guardrails.yaml"


def _wire_feed_to_hub(feed, hub) -> None:
    """F5: typed tick routing — a tick without a usable ``symbol`` is LOUD.

    The slice A wiring passed ``getattr(tick, "symbol", "")`` so symbol-less
    ticks silently produced zero bars (Rin finding F5). The wiring now type
    checks the routing key: a tick without a non-empty ``str`` symbol is
    rejected with a loud per-tick error naming the tick type — never a
    silent zero-bar drop.
    """

    def _on_tick(tick) -> None:
        symbol = getattr(tick, "symbol", None)
        if not isinstance(symbol, str) or not symbol.strip():
            logger.error(
                "[AME Engine] symbol-less tick rejected type=%s — feed wiring bug: "
                "tick carries no usable .symbol; bar production would be silently "
                "zero without this rejection (F5)",
                type(tick).__name__,
            )
            return
        hub.ingest_tick(tick, symbol)

    if feed is not None and hasattr(feed, "on_tick"):
        feed.on_tick(_on_tick)


class AMEEngine:
    """Orchestrates SessionLayer + MarketHub + ControlPlane for one account."""

    def __init__(
        self,
        config,  # AMEConfig
        *,
        session_layer=None,  # SessionLayer | MockSessionLayer
        hub=None,  # MarketHub
        control_plane=None,  # ControlPlane
        slot_table=None,  # SlotTable (Slice B hot slots)
        positions_provider=None,  # Callable[[], int] open-position seam (Slice C)
        session_id=None,  # stable process identity across hot applies
        journal_bus=None,  # JournalBus (Slice C, AME-7)
        kill_switch=None,  # KillSwitch (Slice C, AME-6 posture A)
        risk_authority=None,  # RiskAuthority (Slice C, AME-5)
        gateway=None,  # ExecutionGateway (Slice C, AME-15)
        deals_provider=None,  # Callable[[], list[dict]] broker deal history (day-cap seeding)
        initial_balance=None,  # float; FTMO reference default when None
        risk_budget_pct=None,  # float | None; global concurrent risk budget (card 455dac59)
        positions_detail_provider=None,  # Callable[[], Iterable[OpenPositionRisk] | None]
        watchdog=None,  # HeartbeatWatchdog (AME-R4 wiring); boot() composes when None
        kill_switch_thresholds=None,  # KillSwitchThresholds (card c92b27ca boot-time latch thresholds)
    ) -> None:
        self._config = config
        self._session_layer = session_layer
        self._hub = hub
        self._control_plane = control_plane
        self._slot_table = slot_table
        self._config_watcher = None
        self._positions_provider = positions_provider or (lambda: 0)
        self._session_id = session_id or uuid.uuid4().hex[:12]
        self._handle = None
        self._stop_event = threading.Event()
        # Slice C risk core (REQ AME-5/6/7/15) — constructed in boot() when
        # not injected (tests inject seams; main() lets boot compose).
        self._journal_bus = journal_bus
        self._kill_switch = kill_switch
        self._risk = risk_authority
        self._gateway = gateway
        self._deals_provider = deals_provider
        self._initial_balance = initial_balance
        self._risk_budget_pct = risk_budget_pct
        self._positions_detail_provider = positions_detail_provider
        self._watchdog = watchdog
        # Card c92b27ca: boot-time KillSwitch latch thresholds (None =
        # posture-A defaults). Frozen config consumed in boot(); never
        # retuned afterwards.
        self._kill_switch_thresholds = kill_switch_thresholds

    # ── boot / serve / shutdown ────────────────────────────────────────────

    def boot(self) -> int:
        """Validate config, acquire session, wire hub, start control plane.

        Raises on failure (mapping to exit codes via ``_exit_code_for``);
        returns EXIT_OK on success. No half-start: the control plane only
        starts after the session is acquired (REQ AME-10).
        """
        cfg = self._config
        acp.validate_ame_config(cfg)
        if self._session_layer is None:
            raise ValueError("AMEEngine requires a session layer (main() wires it)")
        if self._hub is None:
            self._hub = amh.MarketHub()
        for symbol in cfg.symbols:
            self._hub.attach_symbol(symbol, cfg.timeframes)
        if self._control_plane is None:
            self._control_plane = acp.ControlPlane(
                cfg, cfg.account_log_dir / "status.json", state_provider=self._engine_snapshot
            )

        # REQ AME-1: acquire the ONE session for this account. Any fault here
        # propagates — the exit-code mapper decides human-required vs transient.
        self._handle = self._session_layer.acquire_session()

        _wire_feed_to_hub(self._handle.feed, self._hub)

        # Slice C (REQ AME-5/6/7/15): journals -> kill switch -> risk
        # authority -> execution gateway. The kill-state load happens BEFORE
        # any slot can act: a latched switch halts new entries from the
        # first check (REQ AME-6 posture A; corrupt state loads LATCHED).
        if self._journal_bus is None:
            self._journal_bus = ajrn.JournalBus(cfg.account_log_dir)
        if self._kill_switch is None:
            self._kill_switch = akill.KillSwitch(
                cfg.account_log_dir / "kill_state.json",
                journal=self._journal_bus,
                thresholds=self._kill_switch_thresholds,
            )
            self._kill_switch.load()
        if self._risk is None:
            # Card 455dac59: a configured risk budget without the per-position
            # detail provider can never be evaluated — fail-loud (boot maps
            # this to the human-required exit class).
            if self._risk_budget_pct is not None and self._positions_detail_provider is None:
                raise acp.ConfigError(
                    f"risk_budget_pct={self._risk_budget_pct!r} requires "
                    "positions_detail_provider (card 455dac59)"
                )
            initial_balance = self._initial_balance
            if initial_balance is None:
                initial_balance = FTMO_REFERENCE_ACCOUNT_SIZE
                logger.warning(
                    "[AME Engine] initial_balance not provided — defaulting to the "
                    "FTMO reference $10,000 (pass --initial-balance to pin the "
                    "account's real Initial Simulated Capital)"
                )
            self._risk = arisk.RiskAuthority(
                initial_balance=initial_balance,
                kill_switch=self._kill_switch,
                journal=self._journal_bus,
                positions_provider=self._positions_provider,
                deals_provider=self._deals_provider,
                risk_budget_pct=self._risk_budget_pct,
                open_positions_detail_provider=self._positions_detail_provider,
            )
            # AME-5 day-caps continuity: seed today's usage from broker deal
            # history so a restart never resets the daily budget mid-day.
            self._risk.seed_from_deals(
                self._deals_provider() if self._deals_provider is not None else ()
            )
        if self._gateway is None:
            self._gateway = aegw.ExecutionGateway(
                risk=self._risk, journal=self._journal_bus
            )

        # Slice B (REQ AME-3): strategy slots + watched-config apply. The
        # initial manifest is applied fail-closed (invalid at boot -> exit-2
        # class); runtime drops are hot-applied by the watcher thread with
        # last-good semantics. Slots ride the hub bar fan-out; the session
        # is NEVER touched by an apply (session id stability is structural).
        if self._slot_table is None:
            self._slot_table = aslots.SlotTable(positions_provider=self._positions_provider)
        if cfg.watched_config is not None:
            watched_path = Path(cfg.watched_config)
            boot_hash = None
            if watched_path.exists():
                # Fail-closed boot (REQ AME-10): a PRESENT but invalid manifest
                # is a human-required reject. An ABSENT manifest is legal (S6:
                # the operator drops it later; the watcher admits on arrival).
                try:
                    initial_doc = acw.load_watched_doc(watched_path)
                    self._slot_table.apply_config(initial_doc)
                    boot_hash = hashlib.sha256(watched_path.read_bytes()).hexdigest()
                except aslots.SlotConfigError as exc:
                    raise acp.ConfigError(
                        f"watched config {watched_path} invalid at boot: {exc}"
                    ) from exc
            self._config_watcher = acw.ConfigWatcher(
                cfg.watched_config, self._slot_table, poll_interval=cfg.poll_interval,
                boot_content_hash=boot_hash,
            )
        # Family-aware per-strategy caps ride the current slot configs (AME-5).
        self._risk.update_slots(
            [slot.config for slot in self._slot_table.slots.values()]
        )
        self._hub.register_bar_callback(
            lambda key, bar, _table=self._slot_table: _table.route_bar(key, bar)
        )

        self._control_plane.update_engine_state(self._engine_snapshot())
        self._control_plane.start()
        # Liveness watchdog wiring (AME-R4; watchdog spec card 86bb9b86):
        # composed against the REAL surfaces — repo-anchored heartbeat file
        # + this account's status.json — and started only AFTER the control
        # plane's synchronous boot snapshot, so the status surface is fresh
        # before the first freshness verdict. The alarm path rides the LIVE
        # journal bus composed above (journal_bus=None is a test-only shape,
        # never a production one: alarms must land in rejections.jsonl).
        if self._watchdog is None:
            # Card 9a754fc7: the AME engine never writes the legacy
            # data/heartbeat_trading.json (that is the old forward-test
            # engine's surface), so wiring it here latches a permanent
            # LIVENESS ALARM. The AME liveness surface is this account's
            # status.json (written every heartbeat_interval); the watchdog
            # runs status-only (heartbeat_path=None skips that surface).
            self._watchdog = acp.HeartbeatWatchdog(
                heartbeat_path=None,
                status_path=cfg.account_log_dir / "status.json",
                journal_bus=self._journal_bus,
            )
        self._watchdog.start()
        if self._config_watcher is not None:
            self._config_watcher.start()
        # AME-15: broker reconciliation loop (cadence capped at 30s).
        self._gateway.start_reconciliation(
            broker_positions_provider=self._positions_provider, cadence=30.0
        )
        logger.info(
            "[AME Engine] booted account=%s mode=%s session=%s already_logged_in=%d host=%s port=%d",
            cfg.account_id, cfg.mode, self._handle.session_state,
            self._handle.already_logged_in_count, cfg.host, cfg.port,
        )
        return EXIT_OK

    def run(self) -> int:
        """Boot, then serve until SIGTERM/SIGINT; clean shutdown -> 0."""
        self._install_signal_handlers()
        try:
            code = self.boot()
        except Exception as exc:  # noqa: BLE001 — exit-code mapping is the contract
            # FAULTED exit path: boot may have started the watchdog before
            # the fault — stop it here so no exit path leaks a poll thread.
            if self._watchdog is not None:
                self._watchdog.stop()
            return self._exit_code_for(exc)
        try:
            while not self._stop_event.wait(0.5):
                pass
        finally:
            self.shutdown()
        return code

    def shutdown(self) -> None:
        """Stop control plane, finalize hub, release session; final status."""
        logger.info("[AME Engine] shutdown begin account=%s", self._config.account_id)
        # Watchdog stops first (clean exit path): it reads the surfaces
        # every other member is about to tear down.
        if self._watchdog is not None:
            self._watchdog.stop()
        if self._config_watcher is not None:
            self._config_watcher.stop()
        if self._gateway is not None:
            self._gateway.stop_reconciliation()
        if self._control_plane is not None:
            self._control_plane.update_engine_state(self._engine_snapshot())
            self._control_plane.stop()
        if self._hub is not None:
            closed = self._hub._builder.finalize_all()
            logger.info(
                "[AME Engine] hub finalized bars=%d stats=%s",
                len(closed), self._hub.stats(),
            )
        if self._session_layer is not None and self._handle is not None:
            self._session_layer.shutdown(self._handle)
        self._handle = None
        logger.info("[AME Engine] shutdown complete account=%s", self._config.account_id)

    # ── internals ──────────────────────────────────────────────────────────

    def _engine_snapshot(self) -> dict:
        """Engine-contributed status sections (session, market, placeholders)."""
        handle = self._handle
        cfg = self._config
        # session_id rides the session section: ControlPlane passes engine
        # sections through verbatim, so process identity is status-visible
        # across hot applies (REQ AME-3 stability proof surface).
        session = (
            {
                "state": handle.session_state,
                "session_id": self._session_id,
                "already_logged_in_count": handle.already_logged_in_count,
                "host": handle.host or cfg.host,
                "port": handle.port or cfg.port,
            }
            if handle is not None
            else {
                "state": "booting",
                "session_id": self._session_id,
                "already_logged_in_count": 0,
            }
        )
        market = self._hub.stats() if self._hub is not None else {}
        # NOTE: ControlPlane.status passes through the KNOWN sections only
        # (session/market/slots/caps_usage/kill_state) — hot_reload watcher
        # stats are reachable programmatically via ConfigWatcher.stats().
        # Slice C (REQ AME-5/15): caps_usage carries the risk counters +
        # promo-gate telemetry + the reconciliation surface.
        caps_usage = self._risk.caps_usage() if self._risk is not None else None
        if caps_usage is not None and self._gateway is not None:
            caps_usage["reconciliation"] = self._gateway.reconciliation_snapshot()
        return {
            "session": session,
            "market": market,
            "slots": self._slot_table.snapshot() if self._slot_table is not None else {},
            "caps_usage": caps_usage,
            "kill_state": (
                self._kill_switch.status() if self._kill_switch is not None else "unknown"
            ),
        }

    def _exit_code_for(self, exc: Exception) -> int:
        """REQ AME-10 mapping: fault class -> exit code."""
        if isinstance(exc, (acp.ConfigError, asl.CredentialError, asl.EndpointViolationError)):
            logger.error("[AME Engine] human-required failure (%s): %s", type(exc).__name__, exc)
            return EXIT_HUMAN_REQUIRED
        if isinstance(exc, asl.TransientSessionError):
            logger.error("[AME Engine] transient failure (%s): %s", type(exc).__name__, exc)
            return EXIT_TRANSIENT
        logger.exception("[AME Engine] unexpected boot failure")
        return EXIT_UNEXPECTED

    def _install_signal_handlers(self) -> None:
        def _handle_signal(signum, _frame) -> None:
            logger.info("[AME Engine] signal %s received — shutting down", signum)
            self._stop_event.set()

        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, _handle_signal)
            except ValueError:
                # Not in the main thread (tests/embedded) — loop stop is manual.
                pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ame_engine",
        description=(
            "AME engine — one process, one cTrader session, N strategies "
            "(slice B: strategy slots + hot enable/disable)."
        ),
    )
    parser.add_argument("--account", type=int, required=True,
                        help="cTrader account id (deployment unit, ADR-1)")
    parser.add_argument("--mode", required=True,
                        help="paper | demo (allowlist; missing/typo/unlisted reject, REQ AME-10)")
    parser.add_argument("--host", default="demo.ctraderapi.com",
                        help="cTrader OpenAPI host (demo pinned by default; live host under paper/demo is a human-required reject, AME-13)")
    parser.add_argument("--port", type=int, default=5035)
    parser.add_argument("--symbol", action="append", dest="symbols",
                        help="symbol to attach (repeatable; default EURUSD)")
    parser.add_argument("--timeframe", type=int, action="append", dest="timeframes",
                        help="bar period in minutes (repeatable; default 5)")
    parser.add_argument("--config", type=Path, default=None,
                        help="watched config yaml path (slice B: hot apply via the config watcher)")
    parser.add_argument("--log-dir", type=Path, default=None,
                        help="log/status root; per-account dir <root>/<account>/ (never /tmp, REQ AME-9). "
                             "Default: <repo>/logs/ame anchored to the repo root, NOT the CWD (F4)")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--heartbeat-interval", type=float, default=10.0)
    parser.add_argument("--mock", action="store_true",
                        help="mock-session boot (zero network IO) — REQUIRED path while "
                             "legacy pid 34400 holds the account session")
    parser.add_argument("--once", action="store_true",
                        help="boot + one heartbeat + clean shutdown (operator smoke / healthcheck)")
    parser.add_argument("--initial-balance", type=float, default=None,
                        help="Initial Simulated Capital for the FTMO caps (REQ AME-5); "
                             "default: the FTMO reference $10,000")
    parser.add_argument("--risk-budget-pct", type=float, default=None,
                        help="Global concurrent risk budget as a fraction of equity, "
                             "e.g. 0.02 (card 455dac59). Replaces the trades/day cap "
                             "for this account; unset = inert (current behavior). "
                             "Research book (account-one) stays exempt by NOT setting it.")
    parser.add_argument("--guardrails", type=Path, default=None,
                        help="per-account guardrails yaml with the BOOT-TIME kill-switch "
                             "latch thresholds (card c92b27ca); default: "
                             "config/engines/<account>/guardrails.yaml. Missing file = "
                             "posture-A defaults; invalid = human-required reject. "
                             "Never hot-applied (REQ AME-3)")
    parser.add_argument("--clear-kill-switch", action="store_true",
                        help="HUMAN-ONLY latch clear (REQ AME-6 posture A): journals the "
                             "clear event and exits before any session is touched; a "
                             "watched-config re-apply can NEVER unlatch the kill switch")
    return parser


def _setup_logging(config) -> None:
    """Persistent per-account logs (REQ AME-9): <log-dir>/<account>/ame.log.

    F1 (Rin MEDIUM): this def previously sat BELOW the ``__main__`` guard,
    so ``python -m ame_engine`` died with NameError before any boot. It must
    stay defined above the guard.
    """
    log_dir = config.account_log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.FileHandler) for h in root.handlers):
        file_handler = logging.FileHandler(log_dir / "ame.log")
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        root.addHandler(file_handler)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
               for h in root.handlers):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        root.addHandler(stream_handler)


def main(argv: list[str] | None = None) -> int:
    """CLI entry: parse args, validate fail-closed, boot, map faults to exit codes.

    Exit-code contract (REQ AME-10): see module docstring. Config validation
    happens BEFORE any session layer is constructed, so a bad mode/args
    combination can never touch credentials or the network.
    """
    args = _build_parser().parse_args(argv)

    symbols = tuple(s.strip().upper() for s in (args.symbols or ("EURUSD",)))
    timeframes = tuple(args.timeframes or (5,))
    config = acp.AMEConfig(
        account_id=args.account,
        mode=args.mode,
        host=args.host,
        port=args.port,
        symbols=symbols,
        timeframes=timeframes,
        watched_config=args.config,
        log_dir=args.log_dir if args.log_dir is not None else _default_log_dir(),
        poll_interval=args.poll_interval,
        heartbeat_interval=args.heartbeat_interval,
    )
    try:
        acp.validate_ame_config(config)
    except acp.ConfigError as exc:
        logger.error("[AME Engine] config reject: %s", exc)
        return EXIT_HUMAN_REQUIRED

    _setup_logging(config)

    # Card 455dac59: risk budget enabled → wire the broker detail provider.
    # Lazy import: the broker client rides the CB1 socket and is only
    # constructed when the budget is actually configured.
    positions_detail_provider = None
    if args.risk_budget_pct is not None:
        from ctrader_broker import BrokerClient  # noqa: PLC0415 — lazy (budget-only)
        import ame_risk_budget_provider as arbp  # noqa: PLC0415 — lazy (budget-only)

        broker_client = BrokerClient()
        positions_detail_provider = arbp.broker_positions_detail_provider(
            broker_client, account_id=config.account_id
        )
        logger.info(
            "[AME Engine] risk budget %.4f of equity enabled — broker detail "
            "provider wired (card 455dac59)", args.risk_budget_pct,
        )

    # Human-only kill-switch clear (REQ AME-6 posture A): a separate,
    # journaled deployment action — exits BEFORE any session layer exists,
    # so a clear can never be confused with a boot path or a config apply.
    if args.clear_kill_switch:
        journal_bus = ajrn.JournalBus(config.account_log_dir)
        kill = akill.KillSwitch(
            config.account_log_dir / "kill_state.json", journal=journal_bus
        )
        before = kill.load()
        after = kill.clear(cleared_by="operator:cli")
        logger.info(
            "[AME Engine] kill-switch clear complete (was latched=%s reason=%r) -> "
            "latched=%s by operator:cli", before.get("latched"), before.get("reason"),
            after.get("latched"),
        )
        print(f"kill-switch cleared: latched={after['latched']}")
        return EXIT_OK

    # Card c92b27ca: boot-time per-account guardrails -> KillSwitch latch
    # thresholds. A MISSING file is a legal unconfigured account (posture-A
    # defaults); a PRESENT-but-INVALID file is a human-required reject. This
    # runs BEFORE any session layer exists (no half-start, REQ AME-10) and
    # after the clear branch — an emergency clear never depends on guardrails.
    guardrails_path = (
        args.guardrails
        if args.guardrails is not None
        else _default_guardrails_path(args.account)
    )
    try:
        kill_switch_thresholds = load_kill_switch_thresholds(guardrails_path)
    except KillSwitchConfigError as exc:
        logger.error("[AME Engine] guardrails reject (%s): %s", guardrails_path, exc)
        return EXIT_HUMAN_REQUIRED
    if not guardrails_path.exists():
        logger.info(
            "[AME Engine] no guardrails file at %s — KillSwitch posture-A "
            "defaults (0.027 / 0.09 / 5)", guardrails_path,
        )

    session_layer = asl.build_session_layer(config, mock=args.mock)
    engine = AMEEngine(
        config,
        session_layer=session_layer,
        initial_balance=args.initial_balance,
        risk_budget_pct=args.risk_budget_pct,
        positions_detail_provider=positions_detail_provider,
        kill_switch_thresholds=kill_switch_thresholds,
    )

    if args.once:
        try:
            code = engine.boot()
        except Exception as exc:  # noqa: BLE001 — exit-code mapping is the contract
            code = engine._exit_code_for(exc)
        if code == EXIT_OK:
            time.sleep(min(config.heartbeat_interval, 0.5))
        engine.shutdown()
        logger.info("[AME Engine] exiting code=%d (--once)", code)
        return code

    code = engine.run()
    logger.info("[AME Engine] exiting code=%d", code)
    return code


if __name__ == "__main__":  # pragma: no cover — CLI entry (F1: below _setup_logging)
    import sys

    sys.exit(main(sys.argv[1:]))
