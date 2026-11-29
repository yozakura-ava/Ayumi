"""Verdict memo renderer — spec slice I4a (card 5a355405).

Normative source: ``docs/specs/confidence-unification-scoring-abstraction.md``
§7.3 (verdict memo contract, :578-611) and §9 I4a (:662).  The renderer
emits the three §7.3 axis blocks as **separate labelled sections** — never
one merged "Confidence" column — under the sentinel discipline of §5.1:

* the ``NOT_APPLICABLE`` sentinel prints **literally** — never blank,
  ``0``, ``—``, or ``N/A``;
* a genuinely missing (``None``) value prints ``—`` (the §7.3 example
  itself renders an absent PBO CI as ``—``; the ban is on hiding the
  sentinel, not on the em dash for absent data);
* a **legacy row** (``validity_schema_version != "1.0"``, §8 M2) opens the
  memo with the verbatim §7.3 banner and renders that row's axis values as
  ``NOT_APPLICABLE`` — a reader must never mistake an unmeasured cell for
  a poorly-measured one;
* tier thresholds are stated inline (§7.3 mandatory rule) using the I1
  constants in ``unified_score`` as the single source of truth;
* a ``REJECT`` tier cell is printed in the validity block **and** named in
  the rejection list;
* a row recorded as ``verdict_eligible=False`` states **which** of the
  three axes blocked it (§7.3 mandatory rule).

Inputs are plain dicts using the §7.2 ``ScorecardRow`` column names
(45-column schema, slices I2/I3) so callers can pass ``row.to_dict()``
output directly.  This module imports only ``scoring.unified_score``
(tier vocabulary + thresholds) — never the producers.
"""

from __future__ import annotations

from typing import Any, Final, Sequence

from scoring.unified_score import (
    NOT_APPLICABLE,
    PBO_TIER_CONDITIONAL_MAX,
    PBO_TIER_PROMOTE_MAX,
)

#: §7.3 block headers — pinned verbatim from the spec's memo example.
SIGNAL_HEADER: Final[str] = "## Signal-time confidence (src/forex_bot/confidence/engine.py)"
META_HEADER: Final[str] = "## ML meta-confidence (src/forex_bot/factory/meta_labeling.py)"
VALIDITY_HEADER: Final[str] = "## Backtest validity (srf/pbo.py · backtest/cpcv.py)"

#: §7.3 legacy banner (v1.1) — verbatim spec text.
LEGACY_BANNER: Final[str] = (
    "LEGACY SCORECARD - confidence axes absent, values shown as "
    "NOT_APPLICABLE because this row predates the unified schema."
)

#: The §7.3 schema version that marks a row as carrying axis data (§8 M2).
CURRENT_SCHEMA_VERSION: Final[str] = "1.0"

_EM_DASH: Final[str] = "—"


def _fmt_float(value: float | None) -> str:
    """Compact fixed-precision float rendering (golden-stable, no locale)."""
    if value is None:
        return _EM_DASH
    return f"{value:.4g}"


def _fmt(value: Any) -> str:
    """§5.1 sentinel-discipline cell renderer.

    ``None`` → ``—``; the ``NOT_APPLICABLE`` sentinel → **literal** (never
    blank/``0``/``—``/``N/A``); ``bool`` → ``true``/``false``; lists of gate
    names → comma-joined (``—`` when empty); numbers → trimmed decimal.
    """
    if value is None:
        return _EM_DASH
    if value is NOT_APPLICABLE or (
        isinstance(value, str) and value == NOT_APPLICABLE
    ):
        return NOT_APPLICABLE
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return _fmt_float(value)
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value) if value else _EM_DASH
    return str(value)


def _row_name(row: dict[str, Any]) -> tuple[str, str]:
    return (
        str(row.get("strategy_id", row.get("strategy", "unknown"))),
        str(row.get("timeframe", row.get("tf", "unknown"))),
    )


def _is_legacy(row: dict[str, Any]) -> bool:
    """§8 M2: absent or ``"0"`` ``validity_schema_version`` ⇒ legacy row."""
    return row.get("validity_schema_version") != CURRENT_SCHEMA_VERSION


def _axis_or_na(row: dict[str, Any], key: str) -> Any:
    """Read an axis column; a legacy row renders ``NOT_APPLICABLE`` instead."""
    if _is_legacy(row):
        # §7.3 banner rule: every axis cell of a legacy row is the sentinel.
        return NOT_APPLICABLE
    return row.get(key)


def _ci_cell(row: dict[str, Any]) -> str:
    """PBO CI cell — ``[lower, upper]`` when both bounds exist, else ``—``."""
    lower = row.get("pbo_ci_lower")
    upper = row.get("pbo_ci_upper")
    if lower is None or upper is None:
        return _EM_DASH
    return f"[{_fmt_float(lower)}, {_fmt_float(upper)}]"


def _blocked_axes(row: dict[str, Any]) -> list[str]:
    """Which of the three axes block eligibility for this row (§7.3 rule).

    The §4.3 impostor guard is ``blocked or final_score == 0.0``.  A
    legacy row (§8 M2) predates the axes entirely — unmeasured is not
    blocked — so it names nothing rather than back-filling inference (M6).
    """
    blocked: list[str] = []
    if not _is_legacy(row):
        signal_last = row.get("signal_final_score_last")
        if row.get("signal_blocked_last") is True or signal_last == 0.0:
            blocked.append("signal")
        if row.get("meta_brier_score") is None:
            blocked.append("meta")
    tier = row.get("pbo_tier")
    if _is_legacy(row):
        # A legacy row predates the axes (§8 M2): unmeasured is not blocked.
        return []
    if tier == NOT_APPLICABLE:
        blocked.append("validity")
    elif tier is not None and tier != "PROMOTE":
        blocked.append("validity")
    return blocked


def render_verdict_memo(rows: Sequence[dict[str, Any]]) -> str:
    """Render the §7.3 verdict memo for the given scorecard rows.

    ``rows`` are dicts with §7.2 column names; each may additionally carry
    ``verdict_eligible`` (``bool`` or ``None``).  Output is deterministic
    (row order preserved, fixed float precision) so golden-file tests can
    pin it byte-for-byte.
    """
    lines: list[str] = []

    if any(_is_legacy(row) for row in rows):
        lines += [LEGACY_BANNER, ""]

    # ── Signal block ──────────────────────────────────────────────────────
    lines += [
        SIGNAL_HEADER,
        "| strategy | tf | final_last | mean_unblocked | blocked | gates_failed "
        "| block_rate | n | n_missing |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        sid, tf = _row_name(row)
        lines.append(
            f"| {sid} | {tf} "
            f"| {_fmt(_axis_or_na(row, 'signal_final_score_last'))} "
            f"| {_fmt(_axis_or_na(row, 'signal_final_score_mean_unblocked'))} "
            f"| {_fmt(_axis_or_na(row, 'signal_blocked_last'))} "
            f"| {_fmt(_axis_or_na(row, 'signal_gates_failed_last'))} "
            f"| {_fmt(_axis_or_na(row, 'signal_block_rate'))} "
            f"| {_fmt(_axis_or_na(row, 'n_signals_scored'))} "
            f"| {_fmt(_axis_or_na(row, 'n_missing_signal'))} |"
        )

    # ── Meta block ────────────────────────────────────────────────────────
    lines += [
        "",
        META_HEADER,
        "| strategy | tf | P(win) mean | p10 | Brier | n_trades | primary_conf "
        "| n_missing |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        sid, tf = _row_name(row)
        lines.append(
            f"| {sid} | {tf} "
            f"| {_fmt(_axis_or_na(row, 'meta_probability_mean'))} "
            f"| {_fmt(_axis_or_na(row, 'meta_probability_p10'))} "
            f"| {_fmt(_axis_or_na(row, 'meta_brier_score'))} "
            f"| {_fmt(_axis_or_na(row, 'meta_n_trades_scored'))} "
            f"| {_fmt(_axis_or_na(row, 'primary_confidence_mean'))} "
            f"| {_fmt(_axis_or_na(row, 'n_missing_meta'))} |"
        )

    # ── Validity block ────────────────────────────────────────────────────
    lines += [
        "",
        VALIDITY_HEADER,
        "| strategy | tf | PBO | CI | tier (Q2) | source |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        sid, tf = _row_name(row)
        legacy = _is_legacy(row)
        tier = row.get("pbo_tier")
        source = row.get("validity_source")
        if legacy:
            # §7.3 banner rule: legacy rows show the sentinel, not blanks.
            pbo_cell = NOT_APPLICABLE
            tier_cell = NOT_APPLICABLE
            source_cell = NOT_APPLICABLE
        else:
            pbo_cell = _fmt(row.get("pbo_value"))
            tier_cell = _fmt(tier)
            source_cell = _fmt(source)
        lines.append(f"| {sid} | {tf} | {pbo_cell} | {_ci_cell(row)} | {tier_cell} | {source_cell} |")

    # ── Inline tier thresholds (§7.3 mandatory rule) ──────────────────────
    lines += [
        "",
        f"Tier thresholds (Q2): promote <{PBO_TIER_PROMOTE_MAX:.2f} / "
        f"conditional {PBO_TIER_PROMOTE_MAX:.2f}–{PBO_TIER_CONDITIONAL_MAX:.2f} / "
        f"reject ≥{PBO_TIER_CONDITIONAL_MAX:.2f}",
    ]

    # ── Rejection list: REJECT cells named (§7.3 mandatory rule) ──────────
    rejects = [
        row
        for row in rows
        if not _is_legacy(row) and row.get("pbo_tier") == "REJECT"
    ]
    if rejects:
        lines += ["", "## Rejection list", ""]
        for row in rejects:
            sid, tf = _row_name(row)
            pbo = _fmt(row.get("pbo_value"))
            lines.append(f"- {sid} / {tf} — REJECT (PBO {pbo})")

    # ── Eligibility blockers: name the axis (§7.3 mandatory rule) ─────────
    blocked_rows = [
        row
        for row in rows
        if row.get("verdict_eligible") is False
    ]
    if blocked_rows:
        lines += ["", "## Eligibility", ""]
        for row in blocked_rows:
            sid, tf = _row_name(row)
            axes = ",".join(_blocked_axes(row))
            if not axes:
                axes = (
                    "pre-schema (no axes measured)"
                    if _is_legacy(row)
                    else "none"
                )
            lines.append(f"- {sid} / {tf} — verdict_eligible=false, blocked by: {axes}")

    lines.append("")
    return "\n".join(lines)
