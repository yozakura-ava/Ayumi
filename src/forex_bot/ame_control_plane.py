"""AME ControlPlane — watched-config ingestion skeleton + status snapshot writer.

Slice A scope (card d758a7e0-d7bd, golden spec
docs/specs/ayumi-engine-framework-1.1.0.md):

- REQ AME-10 surface: the mode allowlist {paper, demo} lives with the config
  this module defines; enforcement wiring lands with the fail-closed
  exit-code contract (m3).
- NFR-3: status.json snapshot incl. watcher ``last_poll_timestamp``, fresh
  <= 30s; the ``[AME Health]`` heartbeat log line extends the legacy
  ``[B5 Periodic]`` pattern (a dead watcher is visible within 30s).
- ADR-2 skeleton: mtime + content-hash poll of the watched yaml. Hot-apply
  semantics (never-apply fields, content-hash dedupe, atomic apply) are
  Slice B — this slice DETECTS and LOGS changes, never applies them.

Frozen-component rule (REQ AME-16): this module composes proven components;
it never edits connection_manager / token_manager / open_api_spot_feed /
risk_guard / kill_switch in any checkout.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import ame_journal as ajrn

logger = logging.getLogger("ayumi.ame.control_plane")

#: REQ AME-10 mode allowlist. Allowlist semantics: missing / typo / unlisted
#: values reject — there is no blocklist path and no default mode.
MODE_ALLOWLIST: frozenset[str] = frozenset({"paper", "demo"})

#: NFR-3 freshness ceiling for status.json (seconds).
STATUS_FRESHNESS_SECONDS = 30.0


class ControlPlaneError(Exception):
    """Base class for control-plane faults."""


class ConfigError(ControlPlaneError):
    """Human-required configuration fault (REQ AME-10 exit code 2).

    Raised for: mode missing / typo / not in MODE_ALLOWLIST, non-positive
    account id, or an unreadable watched-config file at boot.
    """


def utc_now_iso() -> str:
    """UTC timestamp in ISO-8601 (single clock source for status fields)."""
    return datetime.now(timezone.utc).isoformat()


def validate_ame_config(cfg: "AMEConfig") -> None:
    """Fail-loud boot validation (REQ AME-10 allowlist semantics).

    Raises ConfigError (human-required, exit 2) on: mode missing / typo /
    unlisted (exact match against MODE_ALLOWLIST — no case folding, no
    stripping), non-positive account id, non-positive intervals, or empty
    symbol/timeframe sets.
    """
    if cfg.mode not in MODE_ALLOWLIST:
        raise ConfigError(
            f"mode {cfg.mode!r} not in allowlist {sorted(MODE_ALLOWLIST)} "
            "(REQ AME-10: missing/typo/unlisted reject; AME-13: live refuses)"
        )
    if isinstance(cfg.account_id, bool) or not isinstance(cfg.account_id, int) or cfg.account_id <= 0:
        raise ConfigError(f"account_id must be a positive int, got {cfg.account_id!r}")
    if cfg.poll_interval <= 0 or cfg.heartbeat_interval <= 0:
        raise ConfigError(
            f"poll_interval/heartbeat_interval must be positive, got "
            f"{cfg.poll_interval}/{cfg.heartbeat_interval}"
        )
    if not cfg.symbols:
        raise ConfigError("at least one symbol is required")
    if not cfg.timeframes or any(int(tf) <= 0 for tf in cfg.timeframes):
        raise ConfigError(f"timeframes must be positive minute values, got {cfg.timeframes!r}")


@dataclass(frozen=True)
class AMEConfig:
    """Boot configuration for one AME process (one cTrader account).

    One account per process (ADR-1): the account id is the deployment unit,
    not a per-slot field.
    """

    account_id: int
    mode: str  # MODE_ALLOWLIST member; validated at boot (m3), never defaulted
    host: str = "demo.ctraderapi.com"
    port: int = 5035
    symbols: tuple[str, ...] = ("EURUSD",)
    timeframes: tuple[int, ...] = (5,)  # bar periods in minutes
    watched_config: Path | None = None  # watched yaml; Slice B applies changes
    log_dir: Path = Path("logs/ame")  # REQ AME-9: persistent, never /tmp
    poll_interval: float = 2.0  # ADR-2 mtime poll cadence
    heartbeat_interval: float = 10.0  # [AME Health] + status write cadence

    @property
    def account_log_dir(self) -> Path:
        """Per-account log/status directory: logs/ame/<account>/."""
        return self.log_dir / str(self.account_id)


def _content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ControlPlane:
    """Watches config, emits ``[AME Health]``, writes status.json snapshots.

    Slice A: poll + observe + snapshot. Apply is Slice B; this class must
    never mutate engine behavior from a config drop.
    """

    def __init__(
        self,
        config: AMEConfig,
        status_path: Path,
        state_provider: Callable[[], dict] | None = None,
    ) -> None:
        self._config = config
        self._status_path = Path(status_path)
        self._state_provider = state_provider
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._last_poll_timestamp: str | None = None
        self._last_config_hash: str | None = None
        self._config_changes_seen = 0
        self._engine_state: dict = {}
        self._started_at = utc_now_iso()
        self._started_monotonic = time.monotonic()
        self._started = False

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the watcher/heartbeat thread (idempotent)."""
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._stop_event.clear()
        self._poll_thread = threading.Thread(
            target=self._loop, name="ame-control-plane", daemon=True
        )
        self._started = True
        self._poll_thread.start()
        # Boot snapshot is written synchronously so a just-booted engine has
        # status on disk before the first heartbeat interval elapses.
        self.write_status()
        logger.info(
            "[AME Control] watcher started account=%s poll=%.2fs heartbeat=%.2fs",
            self._config.account_id, self._config.poll_interval,
            self._config.heartbeat_interval,
        )

    def stop(self) -> None:
        """Stop the watcher thread; write the final status snapshot.

        No-op (and no status write) if :meth:`start` never ran — a boot that
        failed before the control plane started must not leave a status.json
        implying the engine got that far (REQ AME-10 no-half-start posture).
        """
        if not self._started:
            return
        self._stop_event.set()
        thread = self._poll_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._poll_thread = None
        self._started = False
        self.write_status()
        logger.info("[AME Control] watcher stopped")

    # ── watcher loop ──────────────────────────────────────────────────────

    def _loop(self) -> None:
        last_heartbeat = 0.0
        while not self._stop_event.wait(self._config.poll_interval):
            self._poll_once()
            now = time.monotonic()
            if now - last_heartbeat >= self._config.heartbeat_interval:
                last_heartbeat = now
                self.write_status()
                self._log_health_line()

    def _poll_once(self) -> None:
        """One watched-config poll: hash + change detection, never apply."""
        with self._lock:
            self._last_poll_timestamp = utc_now_iso()
        watched = self._config.watched_config
        if watched is None:
            return
        try:
            data = Path(watched).read_bytes()
        except OSError as exc:
            # Runtime disappearance of the watched file keeps last-good state
            # (slice B contract); it is surfaced, never crash the loop.
            logger.warning("[AME Config] watched file unreadable (%s): %s", watched, exc)
            return
        digest = _content_hash(data)
        with self._lock:
            changed = self._last_config_hash is not None and digest != self._last_config_hash
            self._last_config_hash = digest
            if changed:
                self._config_changes_seen += 1
        if changed:
            logger.warning(
                "[AME Config] change detected hash=%s (apply deferred: slice B)",
                digest[:12],
            )

    def _log_health_line(self) -> None:
        """NFR-3: [AME Health] heartbeat — extends the legacy [B5 Periodic].

        Card 9a754fc7 fix: counters read from the LIVE engine state
        (``_state_provider`` — the engine's current hub stats), not the
        boot-time cached ``_engine_state``, which is frozen before the
        first tick arrives (cache is only the provider-less fallback).
        """
        if self._state_provider is not None:
            engine_state = self._state_provider()
        else:
            with self._lock:
                engine_state = self._engine_state
        market = engine_state.get("market", {})
        session = engine_state.get("session", {})
        ticks = sum(v.get("ticks", 0) for v in market.get("symbols", {}).values())
        bars = market.get("total_bars", 0)
        logger.info(
            "[AME Health] session=%s ticks=%d bars=%d slots=%d last_poll=%s",
            session.get("state", "booting"), ticks, bars,
            len(engine_state.get("slots", {})),
            self._last_poll_timestamp,
        )

    # ── status snapshot ───────────────────────────────────────────────────

    def update_engine_state(self, state: dict) -> None:
        """Replace the engine-contributed section of the snapshot (cheap, fresh)."""
        with self._lock:
            self._engine_state = dict(state)

    def snapshot(self) -> dict:
        with self._lock:
            if self._state_provider is not None:
                engine_state = dict(self._state_provider())
            else:
                engine_state = dict(self._engine_state)
            last_poll = self._last_poll_timestamp
            last_hash = self._last_config_hash
            changes_seen = self._config_changes_seen
        return {
            "schema": "ame.status/1",
            "account_id": self._config.account_id,
            "mode": self._config.mode,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "uptime_seconds": round(time.monotonic() - self._started_monotonic, 3),
            "session": engine_state.get("session", {"state": "booting"}),
            "slots": engine_state.get("slots", {}),
            # REQ AME-5/AMO-15 counters are Slice C; the field exists so the
            # status schema is stable from slice A onward.
            "caps_usage": engine_state.get("caps_usage"),
            "kill_state": engine_state.get("kill_state", "unknown"),
            "market": engine_state.get("market", {}),
            "watcher": {
                "last_poll_timestamp": last_poll,
                "last_config_hash": last_hash,
                "config_changes_seen": changes_seen,
                "watched_config": (
                    str(self._config.watched_config)
                    if self._config.watched_config is not None
                    else None
                ),
            },
            "last_heartbeat": utc_now_iso(),
        }

    def write_status(self) -> dict:
        """Write one status.json snapshot atomically (tmp + os.replace)."""
        snap = self.snapshot()
        self._status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._status_path.with_name(self._status_path.name + ".tmp")
        tmp_path.write_text(json.dumps(snap, indent=2, sort_keys=True))
        os.replace(tmp_path, self._status_path)
        return snap




# ── liveness watchdog (card 86bb9b86-1a61-497e-8399-172c8e393f95) ────────
# Re-specced against the REAL live surfaces — the spec-draft's demo_judge.py
# never existed. Writers verified on the canonical node (2026-11-04):
#   * data/heartbeat_trading.json — legacy forward-test engine, ~5s beat
#     (forward_test_engine._HEARTBEAT_FILE / _HEARTBEAT_INTERVAL_SEC=5.0,
#     atomic tmp+os.replace), fields incl. wall-clock ``last_beat`` ISO.
#   * status.json ``watcher.last_poll_timestamp`` — ControlPlane snapshot
#     (NFR-3 freshness <= 30s), wired to logs/ame/<account>/status.json.
#   * ``[S1 Health]`` log lines — legacy health_monitor per-strategy lines;
#     the AME successor ``[AME Health]`` rides the same logger convention.
# The watchdog is the read-only consumer; engine wiring lands with AME-R4
# (whose allowed_files already include ame_engine.py — C1 anchors untouched
# by this card).

#: Repo root anchored to THIS file's location (parents[2]) — the F4
#: anchoring rule, kept local so defaults never depend on the CWD and the
#: engine module stays untouched (C1 anchor safety).
_REPO_ROOT = Path(__file__).resolve().parents[2]

#: REAL live heartbeat surface on disk.
DEFAULT_HEARTBEAT_PATH = _REPO_ROOT / "data" / "heartbeat_trading.json"

#: A live engine beats every ~5s; three missed beats = stale.
HEARTBEAT_STALE_AFTER_SECONDS = 15.0

#: status.json snapshot cadence is heartbeat_interval (10s default) with
#: last_poll refreshing every poll (2s default); 1.5x the snapshot cadence.
STATUS_STALE_AFTER_SECONDS = 15.0

#: Watchdog poll cadence (seconds).
WATCHDOG_POLL_SECONDS = 5.0

#: NFR-3: stale detection must surface within 30s. Worst case with the
#: defaults is stale_after + poll = 20s.
WATCHDOG_DETECT_DEADLINE_SECONDS = 30.0

#: S3 system-actor attribution for liveness alarms (same family as
#: ame_journal's "system:kill-switch").
LIVENESS_WATCHDOG_ACTOR = "system:liveness-watchdog"


class HeartbeatWatchdog:
    """Liveness watchdog over the real engine surfaces (card 86bb9b86).

    Read-only consumer of the heartbeat file and (optionally) a status.json
    snapshot. A stale / missing / corrupt surface raises ONE journaled,
    VISIBLE alarm per staleness episode: an ERROR log line plus a
    ``rejections.jsonl`` row (kind="liveness_alarm", gate="liveness_watchdog",
    severity="P1") carrying mandatory S3 attribution
    (strategy_id="system:liveness-watchdog", symbol="(account)", tf=0).
    The alarm re-arms automatically once the surfaces go fresh again
    (recovery logs INFO). With ``journal_bus=None`` the alarm is still
    visibly logged — a watchdog outcome is never silence.

    Detection-latency contract (NFR-3): worst case
    ``stale_after + poll_interval``; the defaults bound this at 20s < 30s.
    """

    def __init__(
        self,
        *,
        heartbeat_path: Path | None = None,
        status_path: Path | None = None,
        stale_after: float = HEARTBEAT_STALE_AFTER_SECONDS,
        status_stale_after: float = STATUS_STALE_AFTER_SECONDS,
        poll_interval: float = WATCHDOG_POLL_SECONDS,
        journal_bus: ajrn.JournalBus | None = None,
    ) -> None:
        if stale_after <= 0 or status_stale_after <= 0 or poll_interval <= 0:
            raise ValueError("watchdog thresholds and poll interval must be positive")
        self._heartbeat_path = (
            Path(heartbeat_path) if heartbeat_path is not None else None
        )
        self._status_path = Path(status_path) if status_path is not None else None
        self._stale_after = float(stale_after)
        self._status_stale_after = float(status_stale_after)
        self._poll_interval = float(poll_interval)
        self._journal_bus = journal_bus
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._alarmed = False

    # ── lifecycle ─────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the watchdog poll thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="ame-liveness-watchdog", daemon=True
        )
        self._thread.start()
        logger.info(
            "[AME Watchdog] started heartbeat=%s status=%s stale_after=%.1fs poll=%.1fs",
            self._heartbeat_path, self._status_path, self._stale_after,
            self._poll_interval,
        )

    def stop(self) -> None:
        """Stop the watchdog thread (no-op if never started)."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._thread = None
        logger.info("[AME Watchdog] stopped")

    def _loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            self.check_once()

    @property
    def detect_deadline_seconds(self) -> float:
        """Worst-case time from onset of staleness to a surfaced alarm."""
        return self._stale_after + self._poll_interval

    # ── evaluation ────────────────────────────────────────────────────────

    def check_once(self) -> dict:
        """One liveness evaluation across the configured surfaces.

        Returns ``{"heartbeat": <verdict>, "status": <verdict>|None,
        "alarmed": bool}``. Raises the journaled visible alarm on the
        fresh -> stale transition (episode-latched); a stale -> fresh
        transition logs recovery and re-arms the alarm.
        """
        heartbeat = (
            self._check_heartbeat() if self._heartbeat_path is not None else None
        )
        status = self._check_status() if self._status_path is not None else None
        stale_surfaces = [v for v in (heartbeat, status) if v is not None and v["stale"]]
        with self._lock:
            if stale_surfaces and not self._alarmed:
                self._alarmed = True
                self._raise_alarm(heartbeat, status, stale_surfaces)
            elif not stale_surfaces and self._alarmed:
                self._alarmed = False
                logger.info(
                    "[AME Watchdog] liveness RECOVERED heartbeat_age=%s status_age=%s",
                    heartbeat.get("age_s") if heartbeat else None,
                    status.get("age_s") if status else None,
                )
        return {"heartbeat": heartbeat, "status": status, "alarmed": bool(stale_surfaces)}

    def _check_heartbeat(self) -> dict:
        return self._check_surface(
            path=self._heartbeat_path,
            stale_after=self._stale_after,
            surface="heartbeat",
        )

    def _check_status(self) -> dict:
        return self._check_surface(
            path=self._status_path,
            stale_after=self._status_stale_after,
            surface="status",
            timestamp_keys=("watcher", "last_poll_timestamp"),
        )

    def _check_surface(
        self,
        *,
        path: Path,
        stale_after: float,
        surface: str,
        timestamp_keys: tuple[str, ...] = ("last_beat",),
    ) -> dict:
        """One freshness verdict: missing / corrupt / unparsable / old = stale."""
        verdict: dict = {
            "surface": surface, "path": str(path), "stale": True,
            "age_s": None, "detail": "",
        }
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            verdict["detail"] = f"file unreadable: {exc}"
            return verdict
        try:
            data = json.loads(raw)
            stamp = data
            for key in timestamp_keys:
                stamp = stamp[key]
        except (ValueError, KeyError, TypeError) as exc:
            verdict["detail"] = f"file corrupt or timestamp key missing: {exc!r}"
            return verdict
        try:
            stamp_dt = datetime.fromisoformat(str(stamp))
            if stamp_dt.tzinfo is None:
                stamp_dt = stamp_dt.replace(tzinfo=timezone.utc)
        except ValueError as exc:
            verdict["detail"] = f"unparsable timestamp {stamp!r}: {exc}"
            return verdict
        age = (datetime.now(timezone.utc) - stamp_dt).total_seconds()
        verdict["age_s"] = round(age, 3)
        if age > stale_after:
            verdict["detail"] = (
                f"{surface} timestamp age {age:.1f}s exceeds stale_after {stale_after:.1f}s"
            )
            return verdict
        verdict["stale"] = False
        verdict["detail"] = "fresh"
        return verdict

    # ── alarm path ────────────────────────────────────────────────────────

    def _raise_alarm(
        self, heartbeat: dict, status: dict | None, stale_surfaces: list[dict]
    ) -> None:
        """VISIBLE + journaled alarm (called once per staleness episode)."""
        summary = "; ".join(f"{v['surface']}: {v['detail']}" for v in stale_surfaces)
        # VISIBLE: ERROR level, health-line tag convention — never silence.
        logger.error(
            "[AME Watchdog] LIVENESS ALARM strategy_id=%s [%s] — "
            "engine liveness surface stale; human visibility required",
            LIVENESS_WATCHDOG_ACTOR, summary,
        )
        if self._journal_bus is None:
            return
        try:
            row = self._journal_bus.journal_rejection(
                strategy_id=LIVENESS_WATCHDOG_ACTOR,
                symbol=ajrn.ACCOUNT_SYMBOL,
                tf=0,
                reason=f"liveness stale: {summary}",
                gate="liveness_watchdog",
                kind="liveness_alarm",
                severity="P1",
                detail={"heartbeat": heartbeat, "status": status,
                        "stale_after_s": self._stale_after,
                        "detect_deadline_s": self.detect_deadline_seconds},
            )
        except Exception:
            # A journal fault must never mute the visible alarm path.
            logger.exception("[AME Watchdog] alarm journal write failed (alarm stays visible)")
            return
        logger.info("[AME Watchdog] alarm journaled ts=%s", row.get("ts"))
