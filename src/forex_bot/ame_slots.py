"""AME StrategySlots — N hot-managed strategy slots (REQ AME-3, Slice B).

Card 4a5adf0f: the watched config (atomic-rename yaml drop) is the ONLY
admission path — a new qualifier is admitted with ZERO code changes (S6).
The slot layer therefore has no strategy-name registry: any non-empty
strategy string is admitted from yaml and evaluated through the evaluator
seam (Slice C wires real strategy execution).

Apply semantics (REQ AME-3):
- identical-content / identity-equal re-apply -> STRICT no-op: the slot
  objects are never re-created, bar/warmup state is preserved by
  construction;
- never-apply fields (mode, account identity, kill-state) -> loud reject
  + journal, last-good config keeps running;
- invalid config -> loud reject + journal, last-good keeps running;
- disable with open positions -> CLOSING_ONLY until the positions
  provider reports flat, then DISABLED.

Slots never touch the session: hot applies cannot restart or re-acquire
the cTrader session (session id stability is structural).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

logger = logging.getLogger("ayumi.ame.slots")

#: Watched-config schema tag (ame.slots/1).
SLOTS_SCHEMA = "ame.slots/1"

#: Never-apply fields: boot-time identity/governance values that a hot
#: config drop must never carry (REQ AME-3). Presence alone is a loud
#: reject — mode/account/kill-state live in boot args and the risk core,
#: not in a hot file.
NEVER_APPLY_KEYS: frozenset[str] = frozenset(
    {"mode", "account", "account_id", "kill_state", "kill_switch"}
)

_ALLOWED_TOP_KEYS: frozenset[str] = frozenset({"schema", "slots", "comment"})
_ALLOWED_SLOT_KEYS: frozenset[str] = frozenset(
    {"slot_id", "symbol", "timeframe", "strategy", "enabled", "warmup_bars",
     "hopper_wave_id", "params"}
)

#: Slot lifecycle states.
WARMING_UP = "warming_up"
ACTIVE = "active"
CLOSING_ONLY = "closing_only"
DISABLED = "disabled"


class SlotConfigError(ValueError):
    """Invalid watched slot config — last-good config keeps running."""


class NeverApplyReject(SlotConfigError):
    """A never-apply field was present in a hot config drop (REQ AME-3)."""


@dataclass(frozen=True)
class SlotConfig:
    """One admitted strategy slot (parsed + validated watched yaml entry)."""

    slot_id: str
    symbol: str
    timeframe: int
    strategy: str
    enabled: bool = True
    warmup_bars: int = 0
    hopper_wave_id: str | None = None
    params: dict = field(default_factory=dict)


def parse_slots_config(doc) -> list[SlotConfig]:
    """Parse + validate a watched config document into slot configs.

    Raises NeverApplyReject for never-apply fields and SlotConfigError for
    any schema violation — both are LOUD (caller journals + logs), and a
    raise always means the last-good config keeps running.
    """
    if not isinstance(doc, dict):
        raise SlotConfigError(f"watched config must be a mapping, got {type(doc).__name__}")
    present_never = NEVER_APPLY_KEYS.intersection(doc)
    if present_never:
        raise NeverApplyReject(
            f"never-apply field(s) {sorted(present_never)} in hot config drop — "
            "mode/account identity/kill-state are boot-time values (REQ AME-3); "
            "restart the engine with new boot args instead"
        )
    unknown_top = set(doc) - _ALLOWED_TOP_KEYS
    if unknown_top:
        raise SlotConfigError(f"unknown top-level key(s): {sorted(unknown_top)}")
    if doc.get("schema") != SLOTS_SCHEMA:
        raise SlotConfigError(
            f"schema must be {SLOTS_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    raw_slots = doc.get("slots")
    if not isinstance(raw_slots, list):
        raise SlotConfigError("'slots' must be a list (possibly empty)")

    configs: list[SlotConfig] = []
    seen_ids: set[str] = set()
    for i, entry in enumerate(raw_slots):
        if not isinstance(entry, dict):
            raise SlotConfigError(f"slots[{i}] must be a mapping")
        unknown = set(entry) - _ALLOWED_SLOT_KEYS
        if unknown:
            raise SlotConfigError(f"slots[{i}]: unknown key(s): {sorted(unknown)}")
        slot_id = entry.get("slot_id")
        if not isinstance(slot_id, str) or not slot_id.strip():
            raise SlotConfigError(f"slots[{i}]: slot_id must be a non-empty string")
        if slot_id in seen_ids:
            raise SlotConfigError(f"slots[{i}]: duplicate slot_id {slot_id!r}")
        seen_ids.add(slot_id)
        symbol = entry.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise SlotConfigError(f"slots[{i}] ({slot_id}): symbol must be a non-empty string")
        timeframe = entry.get("timeframe")
        if isinstance(timeframe, bool) or not isinstance(timeframe, int) or timeframe <= 0:
            raise SlotConfigError(
                f"slots[{i}] ({slot_id}): timeframe must be a positive int (minutes)"
            )
        strategy = entry.get("strategy")
        if not isinstance(strategy, str) or not strategy.strip():
            # S6: no registry — any non-empty name is admitted. An empty or
            # non-string name is a yaml defect, not an admission gate.
            raise SlotConfigError(f"slots[{i}] ({slot_id}): strategy must be a non-empty string")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SlotConfigError(f"slots[{i}] ({slot_id}): enabled must be a bool")
        warmup = entry.get("warmup_bars", 0)
        if isinstance(warmup, bool) or not isinstance(warmup, int) or warmup < 0:
            raise SlotConfigError(
                f"slots[{i}] ({slot_id}): warmup_bars must be a non-negative int"
            )
        wave_id = entry.get("hopper_wave_id")
        if wave_id is not None and (not isinstance(wave_id, str) or not wave_id.strip()):
            raise SlotConfigError(
                f"slots[{i}] ({slot_id}): hopper_wave_id must be a non-empty string or null"
            )
        params = entry.get("params", {})
        if not isinstance(params, dict):
            raise SlotConfigError(f"slots[{i}] ({slot_id}): params must be a mapping")
        configs.append(
            SlotConfig(
                slot_id=slot_id,
                symbol=symbol.strip().upper(),
                timeframe=int(timeframe),
                strategy=strategy,
                enabled=enabled,
                warmup_bars=int(warmup),
                hopper_wave_id=wave_id,
                params=dict(params),
            )
        )
    return configs


def _slot_identity(cfg: SlotConfig):
    """Hot-toggle identity: everything except the enabled flag.

    An enabled-only change must keep the slot OBJECT (bar/warmup state
    preserved); any real identity change recreates the slot fresh.
    """
    return (
        cfg.slot_id, cfg.symbol, cfg.timeframe, cfg.strategy,
        cfg.warmup_bars, cfg.hopper_wave_id, tuple(sorted(cfg.params.items())),
    )


class StrategySlot:
    """One strategy slot: bar/warmup state + enable/disable lifecycle."""

    def __init__(
        self,
        config: SlotConfig,
        positions_provider: Callable[[], int | None] | None = None,
    ) -> None:
        self.config = config
        self._positions_provider = positions_provider
        self.state = WARMING_UP
        self.bars_seen = 0
        self.evaluations = 0
        self.transitions: list[str] = []

    # ── bar routing ────────────────────────────────────────────────────────

    def matches_bar_key(self, bar_key: str) -> bool:
        return bar_key == f"{self.config.symbol}:{self.config.timeframe}"

    def route_bar(self, bar_key: str, bar: dict) -> bool:
        """Feed one bar-close to this slot; True if the slot evaluated.

        CLOSING_ONLY slots first re-check the positions provider: flat ->
        DISABLED (the disable completes), still open -> closing-only holds
        (no evaluation). DISABLED slots keep bars_seen for observability
        but never evaluate.
        """
        if not self.matches_bar_key(bar_key):
            return False
        self.bars_seen += 1
        if self.state == DISABLED:
            return False
        if self.state == CLOSING_ONLY:
            open_positions = self._open_positions()
            if open_positions:
                return False
            self._transition(DISABLED, "positions flat — disable completes")
            return False
        if self.state == WARMING_UP and self.bars_seen >= self.config.warmup_bars:
            self._transition(ACTIVE, f"warmup complete ({self.bars_seen}/{self.config.warmup_bars})")
        if self.state == ACTIVE:
            self.evaluations += 1  # evaluator seam — Slice C wires execution
            return True
        return False

    # ── enable / disable (REQ AME-3) ──────────────────────────────────────

    def apply_enabled(self, enabled: bool) -> bool:
        """Apply an enable/disable flag; True if the slot state changed.

        Disable with open positions enters CLOSING_ONLY and holds there
        until the positions provider reports flat (completed on the next
        matching bar, in :meth:`route_bar`). Re-enable recomputes from the
        PRESERVED bar/warmup counters — never a silent warmup reset.
        """
        if enabled and self.state in (DISABLED, CLOSING_ONLY):
            self.state = (
                ACTIVE if self.bars_seen >= self.config.warmup_bars else WARMING_UP
            )
            self._transition(self.state, "re-enabled (bar/warmup state preserved)")
            return True
        if not enabled and self.state in (WARMING_UP, ACTIVE):
            if self._open_positions():
                self._transition(CLOSING_ONLY, "disable requested with open positions")
            else:
                self._transition(DISABLED, "disable requested (flat)")
            return True
        return False

    # ── internals ─────────────────────────────────────────────────────────

    def _open_positions(self) -> bool:
        if self._positions_provider is None:
            return False
        try:
            count = self._positions_provider()
        except Exception as exc:  # noqa: BLE001 — provider faults fail CLOSED
            logger.error(
                "[AME Slots] positions provider failed slot=%s (%s) — treating as OPEN",
                self.config.slot_id, exc,
            )
            return True
        return bool(count)

    def _transition(self, new_state: str, reason: str) -> None:
        self.state = new_state
        self.transitions.append(f"{new_state}: {reason}")
        del self.transitions[:-10]  # bounded history
        logger.info(
            "[AME Slots] slot=%s -> %s (%s)", self.config.slot_id, new_state, reason
        )

    def snapshot(self) -> dict:
        return {
            "slot_id": self.config.slot_id,
            "symbol": self.config.symbol,
            "timeframe": self.config.timeframe,
            "strategy": self.config.strategy,
            "enabled": self.config.enabled,
            "state": self.state,
            "bars_seen": self.bars_seen,
            "evaluations": self.evaluations,
            "warmup_bars": self.config.warmup_bars,
            "hopper_wave_id": self.config.hopper_wave_id,
            "params": self.config.params,
            "transitions": list(self.transitions),
        }


class SlotTable:
    """Registry of strategy slots with hot apply + bar fan-out."""

    def __init__(self, positions_provider: Callable[[], int | None] | None = None) -> None:
        self._slots: dict[str, StrategySlot] = {}
        self._positions_provider = positions_provider

    @property
    def slots(self) -> dict[str, StrategySlot]:
        return self._slots

    # ── hot apply (REQ AME-3) ─────────────────────────────────────────────

    def apply_config(self, doc) -> dict:
        """Apply a parsed watched config document; returns an apply result.

        Strict no-op guarantee: when the parsed configs are identity-equal
        to the running set, NO slot object is touched (bar/warmup state is
        preserved by construction) and the result carries ``noop=True``.
        Raises SlotConfigError on invalid docs — callers keep last-good.
        """
        configs = parse_slots_config(doc)
        current = {sid: slot.config for sid, slot in self._slots.items()}
        new_map = {cfg.slot_id: cfg for cfg in configs}
        if current == new_map:
            return {
                "noop": True,
                "reason": "identity-equal re-apply — slot state preserved",
                "slots": sorted(self._slots),
            }

        added, removed, changed, toggled = [], [], [], []
        for sid in list(self._slots):
            if sid not in new_map:
                del self._slots[sid]
                removed.append(sid)
        for sid, cfg in new_map.items():
            existing = self._slots.get(sid)
            if existing is None:
                slot = StrategySlot(cfg, self._positions_provider)
                if not cfg.enabled:
                    slot.apply_enabled(False)
                self._slots[sid] = slot
                added.append(sid)
            elif _slot_identity(existing.config) != _slot_identity(cfg):
                replacement = StrategySlot(cfg, self._positions_provider)
                if not cfg.enabled:
                    replacement.apply_enabled(False)
                self._slots[sid] = replacement
                changed.append(sid)
            elif existing.config.enabled != cfg.enabled:
                # Enabled-only toggle: keep the slot object so bar/warmup
                # state and transitions survive the hot flip (REQ AME-3).
                existing.config = cfg
                existing.apply_enabled(cfg.enabled)
                toggled.append(sid)

        result = {
            "noop": False,
            "added": added,
            "removed": removed,
            "changed": changed,
            "toggled": toggled,
            "disabled": sorted(
                sid for sid, s in self._slots.items() if s.state in (DISABLED, CLOSING_ONLY)
            ),
            "slots": sorted(self._slots),
        }
        logger.info(
            "[AME Slots] applied slots=%d added=%s removed=%s changed=%s",
            len(self._slots), added, removed, changed,
        )
        return result

    # ── bar fan-out ───────────────────────────────────────────────────────

    def route_bar(self, bar_key: str, bar: dict) -> int:
        """Fan one bar-close to matching slots; returns evaluated count."""
        evaluated = 0
        for slot in self._slots.values():
            try:
                if slot.route_bar(bar_key, bar):
                    evaluated += 1
            except Exception as exc:  # noqa: BLE001 — NFR-7 containment
                logger.error(
                    "[AME Slots] slot %s bar route error: %s", slot.config.slot_id, exc
                )
        return evaluated

    def snapshot(self) -> dict:
        return {sid: slot.snapshot() for sid, slot in sorted(self._slots.items())}
