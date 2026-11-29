"""AME Kill switch — posture A, WIRED (REQ AME-6, Owner ruling Q1).

Slice C (card 279bb0e1-6413-4d96-a4d7-3de530197b4f). Posture A (Owner,
golden spec ``owner_rulings_this_spec``): the kill switch LATCHES on

- daily loss >= 2.7% of initial balance (90% of the 3% cap),
- total drawdown >= 9% of initial balance (90% of the 10% cap),
- 5 consecutive risk rejections.

Latch semantics: new entries halt; OPEN POSITIONS RUN TO THEIR STOPS (no
auto-close). The latch persists across restarts (state file next to the
account journals) and only a HUMAN clears it — ``clear()`` is a separate,
journaled action reachable ONLY through the explicit method (engine CLI
``--clear-kill-switch``); a watched-config re-apply can never unlatch
(kill-state is a never-apply field, REQ AME-3).

Fail-safe (council N4): a corrupt or unreadable kill-state file loads as
LATCHED — the engine fails toward safe, never toward unlatched.

Card c92b27ca: the latch thresholds are per-instance boot-time config
(``risk.kill_switch_config.KillSwitchThresholds``, loaded from the per-account
``config/engines/<account>/guardrails.yaml`` or passed as a boot arg). The
module constants remain as the DEFAULTS — an unconfigured switch is
byte-identical to the pre-move posture-A behavior. Thresholds are
boot-time ONLY: the dataclass is frozen and no method retunes them, so a
watched-config apply can never set, move, or unlatch a kill-state (REQ AME-3
unchanged).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

import ame_journal as ajrn
from risk.kill_switch_config import (
    KillSwitchThresholds,
)

logger = logging.getLogger("ayumi.ame.kill_switch")

#: Posture A latch thresholds (fractions of initial balance; Owner Q1).
#: Since card c92b27ca these are the DEFAULTS backing the per-instance boot
#: config (``KillSwitchThresholds``); canonical home:
#: ``risk.kill_switch_config``. Values unchanged.
LATCH_DAILY_LOSS_FRACTION = KillSwitchThresholds.daily_loss_fraction  # 90% of the 3% FTMO daily cap -> 0.027
LATCH_TOTAL_DD_FRACTION = KillSwitchThresholds.total_dd_fraction      # 90% of the 10% FTMO max-loss cap -> 0.09

#: Consecutive risk-rejection latch trigger (posture A). Default of the
#: per-instance boot config (card c92b27ca); canonical home:
#: ``risk.kill_switch_config``.
LATCH_CONSECUTIVE_REJECTIONS = KillSwitchThresholds.consecutive_rejections  # -> 5

#: Kill-state file schema tag.
KILL_STATE_SCHEMA = "ame.killstate/1"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class KillSwitch:
    """Persistent latch state + posture-A threshold evaluation.

    Thread-safe (engine threads call from control plane, risk checks and
    the reconciliation loop). State file lives OUTSIDE the watched-config
    path (account log dir) — the config apply path cannot touch it.
    """

    def __init__(
        self, state_path: Path, journal: ajrn.JournalBus | None = None,
        thresholds: KillSwitchThresholds | None = None,
    ) -> None:
        """``thresholds``: boot-time latch thresholds (card c92b27ca).

        ``None`` (or omitted) = posture-A defaults (0.027 / 0.09 / 5) —
        byte-identical to the pre-move constants. A non-None value must be a
        ``KillSwitchThresholds`` (validated + FROZEN at construction), which
        structurally bars any hot-apply path from retuning a live switch.
        """
        if thresholds is not None and not isinstance(thresholds, KillSwitchThresholds):
            raise TypeError(
                "thresholds must be a risk.kill_switch_config.KillSwitchThresholds "
                f"(boot-time config), got {type(thresholds).__name__}"
            )
        self._thresholds = thresholds if thresholds is not None else KillSwitchThresholds()
        self._path = Path(state_path)
        self._journal = journal
        self._lock = threading.Lock()
        self._latched = False
        self._reason = ""
        self._latched_at: str | None = None
        self._consecutive_rejections = 0

    # ── state load / persist ────────────────────────────────────────────────

    def load(self, now: datetime | None = None) -> dict:
        """Load persisted state; corrupt/unreadable -> LATCHED (fail safe).

        A missing file is a legal first boot (fresh, unlatched, persisted so
        the file exists from then on). Any OTHER read/parse fault — corrupt
        JSON, wrong shape, unwritable/garbage path — fails LATCHED (council
        N4) and the failsafe latch itself is journaled + persisted.
        """
        now = now or datetime.now(timezone.utc)
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._persist(now=now)
            return self.status()
        except OSError as exc:
            return self._latch_failsafe(f"kill-state file unreadable: {exc}", now=now)
        try:
            doc = json.loads(raw)
            if not isinstance(doc, dict) or not isinstance(doc.get("latched"), bool):
                raise ValueError("kill-state doc must be an object with boolean 'latched'")
        except (json.JSONDecodeError, ValueError) as exc:
            return self._latch_failsafe(f"kill-state file corrupt: {exc}", now=now)
        with self._lock:
            self._latched = bool(doc["latched"])
            self._reason = str(doc.get("reason", ""))
            self._latched_at = doc.get("latched_at")
            self._consecutive_rejections = max(
                0, int(doc.get("consecutive_rejections", 0))
            )
        if self._latched:
            logger.warning(
                "[AME Kill] loaded LATCHED state from %s (reason=%s latched_at=%s)",
                self._path, self._reason, self._latched_at,
            )
        return self.status()

    def _persist(self, now: datetime | None = None) -> None:
        """Atomic state write (tmp + os.replace); failures are loud, never
        silently dropped (the in-memory latch still governs this process)."""
        now = now or datetime.now(timezone.utc)
        doc = {
            "schema": KILL_STATE_SCHEMA,
            "latched": self._latched,
            "reason": self._reason,
            "latched_at": self._latched_at,
            "consecutive_rejections": self._consecutive_rejections,
            "updated_at": ajrn.utc_now_iso(),
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.error("[AME Kill] state persist failed (%s): %s", self._path, exc)

    def _latch_failsafe(self, reason: str, *, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._latched = True
            self._reason = reason
            self._latched_at = utc_now_iso()
        logger.error("[AME Kill] FAILSAFE LATCH: %s", reason)
        self._journal_decision("kill_state_failsafe", reason, now=now)
        self._persist(now=now)
        return self.status()

    def _journal_decision(self, kind: str, reason: str, *, now: datetime) -> None:
        if self._journal is None:
            return
        self._journal.journal_decision(
            strategy_id=ajrn.SYSTEM_ACTOR, symbol=ajrn.ACCOUNT_SYMBOL, tf=0,
            reason=reason, decision=kind, gate="kill_switch",
            detail={"state_path": str(self._path)},
        )

    # ── latch evaluation ────────────────────────────────────────────────────

    @property
    def latched(self) -> bool:
        with self._lock:
            return self._latched

    def evaluate(
        self, *, daily_loss_fraction: float | None = None,
        total_dd_fraction: float | None = None, now: datetime | None = None,
    ) -> dict:
        """Posture-A threshold check; latches at >= 2.7% daily / >= 9% DD.

        Fractions of initial balance. An existing latch never auto-clears,
        not on threshold recovery and not on a day boundary (REQ AME-6).
        """
        now = now or datetime.now(timezone.utc)
        reasons: list[str] = []
        # Per-instance boot-time thresholds (card c92b27ca): read-only views
        # of the frozen config — never settable after construction.
        daily_threshold = self._thresholds.daily_loss_fraction
        dd_threshold = self._thresholds.total_dd_fraction
        if daily_loss_fraction is not None and daily_loss_fraction >= daily_threshold:
            reasons.append(
                f"daily loss {daily_loss_fraction:.4f} >= latch threshold "
                f"{daily_threshold:.4f}"
            )
        if total_dd_fraction is not None and total_dd_fraction >= dd_threshold:
            reasons.append(
                f"total drawdown {total_dd_fraction:.4f} >= latch threshold "
                f"{dd_threshold:.4f}"
            )
        if reasons:
            with self._lock:
                newly = not self._latched
                if newly:
                    self._latched = True
                    self._reason = "; ".join(reasons)
                    self._latched_at = utc_now_iso()
            if newly:
                logger.error("[AME Kill] LATCHED: %s", self._reason)
                self._journal_decision("kill_state_latch", self._reason, now=now)
                self._persist(now=now)
        return self.status()

    # ── consecutive risk rejections ─────────────────────────────────────────

    def note_rejection(self, now: datetime | None = None) -> int:
        """Count one risk rejection; latch at the configured trigger
        (default: the posture-A constant, card c92b27ca)."""
        now = now or datetime.now(timezone.utc)
        rejection_trigger = self._thresholds.consecutive_rejections
        with self._lock:
            self._consecutive_rejections += 1
            count = self._consecutive_rejections
            newly = not self._latched and count >= rejection_trigger
            if newly:
                self._latched = True
                self._reason = (
                    f"{count} consecutive risk rejections >= latch trigger "
                    f"{rejection_trigger}"
                )
                self._latched_at = utc_now_iso()
        if newly:
            logger.error("[AME Kill] LATCHED: %s", self._reason)
            self._journal_decision("kill_state_latch", self._reason, now=now)
        self._persist(now=now)
        return count

    def reset_rejections(self, now: datetime | None = None) -> None:
        """A fully-approved check ends the consecutive-rejection streak."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            if self._consecutive_rejections == 0:
                return
            self._consecutive_rejections = 0
        self._persist(now=now)

    # ── human-only clear (REQ AME-6 posture A) ──────────────────────────────

    def clear(self, *, cleared_by: str, now: datetime | None = None) -> dict:
        """Clear the latch — HUMAN-ONLY, journaled, outside watched config.

        Reachable ONLY via this explicit method (engine CLI
        ``--clear-kill-switch``). There is no config path to here: kill-state
        is a never-apply watched field (REQ AME-3) and no automatic path
        (threshold recovery, day boundary, restart) calls clear.
        """
        now = now or datetime.now(timezone.utc)
        if not cleared_by or not str(cleared_by).strip():
            raise ValueError("kill-switch clear requires an explicit human actor id")
        with self._lock:
            was = self._latched
            self._latched = False
            self._reason = ""
            self._latched_at = None
            self._consecutive_rejections = 0
        self._journal_decision(
            "kill_switch_clear", f"latch cleared by {cleared_by}", now=now
        )
        self._persist(now=now)
        logger.warning("[AME Kill] latch cleared by %s (was latched=%s)", cleared_by, was)
        return self.status()

    # ── status surface ───────────────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            return {
                "schema": KILL_STATE_SCHEMA,
                "latched": self._latched,
                "reason": self._reason,
                "latched_at": self._latched_at,
                "consecutive_rejections": self._consecutive_rejections,
                "state_path": str(self._path),
                # Per-instance boot-time thresholds (card c92b27ca) — same
                # values as the pre-move constants when unconfigured.
                "latch_triggers": {
                    "daily_loss_fraction": self._thresholds.daily_loss_fraction,
                    "total_dd_fraction": self._thresholds.total_dd_fraction,
                    "consecutive_rejections": self._thresholds.consecutive_rejections,
                },
            }
