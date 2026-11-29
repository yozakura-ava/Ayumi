"""KillSwitch latch-threshold boot-time config (card c92b27ca, REQ AME-6).

Posture-A latch thresholds move from ``ame_kill_switch`` module constants to
a per-account BOOT-TIME config surface. This module is the self-contained
loader: it imports NOTHING from the ``ame_*`` engine modules (parallel B1
worktree ships its own guardrail yaml surface — no coupling), only stdlib +
PyYAML.

Surface: ``config/engines/<account>/guardrails.yaml``::

    kill_switch:
      daily_loss_fraction: 0.027   # latch at >= fraction of initial balance
      total_dd_fraction: 0.09      # latch at >= fraction of initial balance
      consecutive_rejections: 5    # latch at >= N consecutive risk rejects

Boot semantics:
- MISSING file   -> defaults (unconfigured account; posture-A behavior is
  byte-identical to the pre-move constants 0.027 / 0.09 / 5).
- PRESENT+VALID  -> configured thresholds feed ``KillSwitch`` construction.
- PRESENT+INVALID-> ``KillSwitchConfigError`` -> engine boot maps to the
  human-required exit class (exit 2). Never a silent default.

BOOT-TIME ONLY (REQ AME-3): these values exist only on the ``KillSwitch``
instance built during ``boot()``. There is no hot-apply path — the watched
config apply path (``ame_slots``) rejects kill-state/threshold keys, and the
dataclass is frozen, so thresholds can never change in a running process.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

#: Canonical posture-A defaults — post-move home of the former
#: ``ame_kill_switch`` module constants. Values UNCHANGED (card AC4).
DEFAULT_DAILY_LOSS_FRACTION = 0.027  # 90% of the 3% FTMO daily cap
DEFAULT_TOTAL_DD_FRACTION = 0.09     # 90% of the 10% FTMO max-loss cap
DEFAULT_CONSECUTIVE_REJECTIONS = 5

#: Guardrails yaml section key holding the kill-switch block.
SECTION_KEY = "kill_switch"

#: Keys recognized inside the kill_switch section (unknown = reject, so a
#: typo can never silently leave a threshold on its default).
_ALLOWED_KEYS = frozenset(
    {"daily_loss_fraction", "total_dd_fraction", "consecutive_rejections"}
)


class KillSwitchConfigError(ValueError):
    """Invalid kill_switch guardrails config — fail loud at boot, human fixes."""


def _validated_fraction(name: str, value) -> float:
    """A latch fraction must be a real number strictly inside (0, 1)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise KillSwitchConfigError(
            f"kill_switch.{name} must be a number strictly in (0, 1), got {value!r}"
        )
    fraction = float(value)
    # `not (0 < x < 1)` also rejects NaN/inf (every comparison is False).
    if not 0.0 < fraction < 1.0:
        raise KillSwitchConfigError(
            f"kill_switch.{name} must be strictly in (0, 1), got {value!r}"
        )
    return fraction


def _validated_rejections(value) -> int:
    """The rejection trigger must be an int >= 1 (bool is not an int here)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise KillSwitchConfigError(
            f"kill_switch.consecutive_rejections must be an int >= 1, got {value!r}"
        )
    if value < 1:
        raise KillSwitchConfigError(
            f"kill_switch.consecutive_rejections must be >= 1, got {value!r}"
        )
    return int(value)


@dataclass(frozen=True)
class KillSwitchThresholds:
    """Per-instance posture-A latch thresholds (fractions of initial balance).

    Frozen: a constructed instance is immutable, which structurally enforces
    the boot-time-only rule — no hot-apply path can retune a running switch.
    Validation runs at construction, so an invalid value can never reach a
    live ``KillSwitch``.
    """

    daily_loss_fraction: float = DEFAULT_DAILY_LOSS_FRACTION
    total_dd_fraction: float = DEFAULT_TOTAL_DD_FRACTION
    consecutive_rejections: int = DEFAULT_CONSECUTIVE_REJECTIONS

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "daily_loss_fraction",
            _validated_fraction("daily_loss_fraction", self.daily_loss_fraction),
        )
        object.__setattr__(
            self, "total_dd_fraction",
            _validated_fraction("total_dd_fraction", self.total_dd_fraction),
        )
        object.__setattr__(
            self, "consecutive_rejections",
            _validated_rejections(self.consecutive_rejections),
        )

    @classmethod
    def from_mapping(cls, mapping) -> "KillSwitchThresholds":
        """Build from a kill_switch config mapping; omitted keys = defaults.

        Unknown keys are a loud reject (a misspelled threshold must never
        silently fall back to the default and look configured).
        """
        if not isinstance(mapping, dict):
            raise KillSwitchConfigError(
                f"kill_switch section must be a mapping, got {type(mapping).__name__}"
            )
        unknown = set(mapping) - _ALLOWED_KEYS
        if unknown:
            raise KillSwitchConfigError(
                f"unknown kill_switch key(s): {sorted(unknown)} "
                f"(allowed: {sorted(_ALLOWED_KEYS)})"
            )
        return cls(
            daily_loss_fraction=mapping.get(
                "daily_loss_fraction", DEFAULT_DAILY_LOSS_FRACTION
            ),
            total_dd_fraction=mapping.get(
                "total_dd_fraction", DEFAULT_TOTAL_DD_FRACTION
            ),
            consecutive_rejections=mapping.get(
                "consecutive_rejections", DEFAULT_CONSECUTIVE_REJECTIONS
            ),
        )


def load_kill_switch_thresholds(path: str | Path) -> KillSwitchThresholds:
    """Load boot-time KillSwitch thresholds from a guardrails yaml file.

    MISSING file -> defaults (legal unconfigured account). Present file:
    the ``kill_switch`` section is parsed + validated; a missing/null
    section is also defaults. Any present-but-invalid content raises
    ``KillSwitchConfigError`` (fail loud, never a silent default).
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return KillSwitchThresholds()
    except OSError as exc:
        raise KillSwitchConfigError(
            f"guardrails file {path} unreadable: {exc}"
        ) from exc
    try:
        doc = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise KillSwitchConfigError(
            f"guardrails file {path} is not valid yaml: {exc}"
        ) from exc
    if doc is None:  # empty file — unconfigured
        return KillSwitchThresholds()
    if not isinstance(doc, dict):
        raise KillSwitchConfigError(
            f"guardrails file {path} must be a mapping, got {type(doc).__name__}"
        )
    section = doc.get(SECTION_KEY)
    if section is None:  # no kill_switch section — unconfigured
        return KillSwitchThresholds()
    try:
        return KillSwitchThresholds.from_mapping(section)
    except KillSwitchConfigError as exc:
        raise KillSwitchConfigError(f"guardrails file {path}: {exc}") from exc
