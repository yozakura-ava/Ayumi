"""Per-account yaml surface for :class:`risk.engine.GuardrailConfig` (B1).

Card 5e553ef7 — sprint 2026-11-26-ava-ftmo-dreaming P3, parent 711813af.
Closes profile §3.5 flag B1 (``data/reports/ftmo-safeguard-profile-2026-11-26.md``):
``GuardrailConfig`` was constructor-only, so the armed soft thresholds
(S3-soft 1.5%/2.5%, S4 8%, S7, S8) could only be changed in code.

Surface (boot-time only — config deploy + restart, profile §3.1):

    config/engines/<account_id>/guardrails.yaml

Every one of the six ``GuardrailConfig`` fields is overridable per account.
An absent file, an empty file, or absent keys fall back to the current
``GuardrailConfig`` defaults (backward compatible).

Fail-loud contract (profile-critical — never silently clamp)
------------------------------------------------------------
* Malformed yaml, a non-mapping document, an unknown key, or a wrongly
  typed value raises ``ValueError`` naming the file and the problem.
* Value invariants stay in ``GuardrailConfig.__post_init__`` — invalid
  values raise at construction, they are never clamped into range.
* A misspelled key (e.g. ``per_trade_risk:``) is a LOUD error, not a
  silently-ignored no-op at the default.

Design guardrails (profile §3.4 / §3.5 — boundaries of this card)
-----------------------------------------------------------------
* FTMO hard caps (``FTMO_DAILY_DD_LIMIT_PCT`` 3% / ``FTMO_TOTAL_DD_LIMIT_PCT``
  10%) remain module constants in :mod:`risk.ftmo_params`.  They are NOT a
  yaml key and never will be — attempting one is rejected as an unknown key.
* KillSwitch thresholds (posture-A 2.7%/9%/5-rejections in
  ``ame_kill_switch.py``) are §3.5 flag B2's scope — untouched here.
* The hot-apply watched manifest (``ame_config_watcher.py``) stays
  slots-only by design; arming S1–S9 cannot be flipped hot.  This loader is
  boot-time only.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from risk.engine import GuardrailConfig

# Repo root is three parents above this file:
# <repo>/src/forex_bot/risk/guardrail_yaml.py
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_CONFIG_ROOT = _REPO_ROOT / "config"

#: The six GuardrailConfig fields — the ONLY keys accepted in
#: guardrails.yaml.  Everything else (including any FTMO hard-cap key)
#: fails loud as an unknown key.
GUARDRAIL_YAML_FIELDS: tuple[str, ...] = (
    "max_concurrent_positions",
    "per_trade_risk_pct",
    "slippage_threshold_pips",
    "daily_dd_scale_threshold",
    "daily_dd_stop_threshold",
    "total_dd_stop_threshold",
)

_INT_FIELDS: frozenset[str] = frozenset({"max_concurrent_positions"})


def guardrails_yaml_path(
    account_id: str | int,
    config_root: str | Path | None = None,
) -> Path:
    """Return ``<config_root>/engines/<account_id>/guardrails.yaml``.

    ``config_root`` defaults to the repo ``config/`` directory (the deploy
    shape from profile §3: one process per account under
    ``ayumi-engine@.service``).  ``account_id`` must be a bare directory
    name — path separators and ``..`` are rejected loud.
    """
    acct = str(account_id)
    if (
        not acct
        or acct in (".", "..")
        or "/" in acct
        or "\\" in acct
    ):
        raise ValueError(
            f"account_id must be a bare directory name (no separators, no '..'), got {acct!r}"
        )
    root = Path(config_root) if config_root is not None else _DEFAULT_CONFIG_ROOT
    return root / "engines" / acct / "guardrails.yaml"


def _coerce_field(path: Path, key: str, value: object) -> int | float:
    """Type-check one yaml value; wrong type is a LOUD error, never coerced silently."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{path}: {key} must be a number, got {value!r}")
    if key in _INT_FIELDS:
        if isinstance(value, int):
            return value
        raise ValueError(
            f"{path}: {key} must be an int (whole number of positions), got {value!r}"
        )
    if isinstance(value, (int, float)):
        return float(value)
    raise ValueError(f"{path}: {key} must be a number, got {value!r}")


def load_guardrail_overrides(
    account_id: str | int,
    config_root: str | Path | None = None,
) -> dict[str, int | float]:
    """Load raw per-account guardrail overrides.

    Absent file → ``{}`` (all defaults — backward compat).  Present file →
    mapping of the subset of :data:`GUARDRAIL_YAML_FIELDS` that appears in
    it, type-checked.  Any structural problem raises ``ValueError``.
    """
    path = guardrails_yaml_path(account_id, config_root)
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    try:
        doc = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid yaml: {exc}") from exc
    if doc is None:
        # Empty file / comments only → defaults (backward compat).
        return {}
    if not isinstance(doc, dict):
        raise ValueError(
            f"{path}: expected a mapping of GuardrailConfig fields, got {type(doc).__name__}"
        )
    unknown = sorted(str(k) for k in doc if k not in GUARDRAIL_YAML_FIELDS)
    if unknown:
        raise ValueError(
            f"{path}: unknown guardrail key(s) {unknown}; allowed keys are "
            f"{sorted(GUARDRAIL_YAML_FIELDS)}. FTMO hard caps (daily 3% / total 10%) are "
            "LOCKED module constants in risk/ftmo_params.py and are NOT a yaml surface "
            "(profile §3.4); KillSwitch thresholds are B2's scope."
        )
    return {str(k): _coerce_field(path, str(k), v) for k, v in doc.items()}


def load_guardrail_config(
    account_id: str | int,
    config_root: str | Path | None = None,
) -> GuardrailConfig:
    """Build the per-account :class:`GuardrailConfig` from its yaml surface.

    ``config/engines/<account_id>/guardrails.yaml``; absent file or keys →
    current defaults.  Invalid yaml or invalid values fail loud through
    ``GuardrailConfig.__post_init__`` — never silently clamped.
    """
    path = guardrails_yaml_path(account_id, config_root)
    overrides = load_guardrail_overrides(account_id, config_root)
    try:
        return GuardrailConfig(**overrides)
    except ValueError as exc:
        # Re-raise with the account/file context attached; chain keeps the
        # original __post_init__ message.  This is the fail-loud path.
        raise ValueError(f"{path}: invalid guardrails.yaml for account {account_id}: {exc}") from exc


__all__ = [
    "GUARDRAIL_YAML_FIELDS",
    "guardrails_yaml_path",
    "load_guardrail_overrides",
    "load_guardrail_config",
]
