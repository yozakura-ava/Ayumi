"""Slice I3 acceptance tests — ValidationVerdict → §7.2 validity-axes wiring.

Normative source: docs/specs/confidence-unification-scoring-abstraction.md —
§4.5 (ValidityAxis field semantics), §4.6a-d (the four footguns the wiring
routes around), §5.1 (sentinel rules — Absent is ``None`` with a cause,
never silently zero-filled), §5.2 (tier vocabulary; out-of-domain inputs),
§6.1 / :368-370 (additive columns only — the default path's ranking is
untouched), §7.1 (adapter map), §7.2.1 (1:1 column mapping incl. the two
REUSED stamps), §7.4 / :618-620 (I4b pre-guard — gate binding stays
NOT_APPLICABLE-safe, GO/REJECT behavior unchanged), §8 M2/M4/M5/M9.

Card bea64eb3 (confidence engine slice I3, BQES checklist
``data/build-checklists/bea64eb3-5e73-4681-911f-cf329cece466.json``).  The
byte-identical-ranking guarantee is proven in the companion golden test
(``tests/tournament/test_scorecard_golden_parity.py`` — full
ValidationRunner→scorecard pass over all 20 registered ids, dual-seed);
this file pins the mapping, the sentinels, and the gate pre-guard at unit
level, plus one end-to-end runner→stamp pass through a live
:class:`ValidationRunner`.

Tests are pure (no market data fetch, no git) and stay in the
HR5-targeted envelope.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, fields as dc_fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pytest

from scoring.unified_score import (
    NOT_APPLICABLE,
    PBO_ABSENT_CAUSE_INSUFFICIENT_TRIALS,
    PBO_ABSENT_CAUSE_NOT_OPTUNA_DERIVED,
    PBO_ABSENT_CAUSE_PRESENT,
    VERDICT_VALIDITY_COLUMNS,
    classify_dsr_pvalue,
    pbo_absent_cause_for,
    pbo_tier,
    verdict_validity_columns,
)
from tournament.scorecard import (
    NO_RANKING_STATEMENT,
    SCORECARD_ROW_COLUMNS,
    Scorecard,
    ScorecardRow,
    ranking_ordering_statement,
    row_with_validation_verdict,
)
from forex_bot.factory.template import (
    TRENDING,
    ParamKind,
    ParamSpec,
    StrategyTemplate,
)
from forex_bot.factory.validation_runner import (
    CandidateSpec,
    ValidationRunner,
    ValidationVerdict,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


# ── Local helpers (self-contained; mirrors tests/factory/test_validation_runner.py) ──


def _row() -> ScorecardRow:
    """A legacy-shaped row exactly as the harness emits it (M1 defaults on)."""
    return ScorecardRow(
        strategy_id="srmr_plus",
        symbol="USDJPY",
        timeframe="H1",
        return_pct=1.5,
        max_dd_pct=2.0,
        daily_dd_breaches=0,
        total_dd_breaches=0,
        trade_count=2,
        source="synthetic",
    )


def _verdict(**overrides: Any) -> ValidationVerdict:
    """A WF-success verdict for a params-empty (PBO not attempted) candidate."""
    base: dict[str, Any] = dict(
        candidate_id="srmr_plus",
        archetype_id="srmr",
        pair="USDJPY",
        timeframe="H1",
        tier="B",
        windows_passed=6,
        windows_total=8,
        total_trades=120,
        mean_sharpe=0.4,
        mean_profit_factor=1.1,
        mean_win_rate=0.52,
        max_drawdown=0.08,
        dsr_pvalue=0.012,
        n_trials_used=12,
        pbo_score=None,
        pbo_tier_ceiling="N/A",
        cost_sensitivity=0.18,
        reason="",
        ran_at="2026-11-16T00:00:00+00:00",
    )
    base.update(overrides)
    return ValidationVerdict(**base)


class _ProbeStrategy:
    """Sentinel ISignalStrategy-like object (``.name`` + ``.evaluate``)."""

    def __init__(self, archetype_id: str) -> None:
        self.name = f"{archetype_id}_sentinel"
        self.evaluated = 0

    def evaluate(self, state: Any) -> None:
        self.evaluated += 1
        return None

    def reset(self) -> None:
        self.evaluated = 0


@dataclass(frozen=True)
class _ParametricTemplate(StrategyTemplate):
    """Template with a non-empty ``param_space`` so params are accepted."""

    archetype_id: str = "test_parametric"
    description: str = "parametric template for the I3 end-to-end pass"
    default_pairs: tuple[str, ...] = ("EURUSD",)
    default_timeframes: tuple[str, ...] = ("H1",)
    regime_affinity: tuple[str, ...] = (TRENDING,)

    def __post_init__(self) -> None:
        super().__post_init__()

    @property
    def param_space(self) -> tuple[ParamSpec, ...]:
        return (
            ParamSpec("roc_period", ParamKind.INT, low=5, high=30, step=1),
            ParamSpec("adx_min", ParamKind.FLOAT, low=15.0, high=30.0),
        )

    def default_params(self) -> dict[str, Any]:
        return {"roc_period": 14, "adx_min": 20.0}

    def regime_filter(self) -> tuple[str, ...] | None:
        return self.regime_affinity

    def build_strategy(self, params: Mapping[str, Any], pair: str) -> Any:
        return _ProbeStrategy(archetype_id=self.archetype_id)


#: §7.2.1 accounting — the 4 verdict fields the adapter reads, and the 20
#: verdict fields with NO §4.3-4.5 mapping (spec dispositions in the test
#: docstring below).  4 + 20 == all 24 ValidationVerdict fields.
ADAPTER_READ_FIELDS: frozenset[str] = frozenset({
    "pbo_score",
    "pbo_tier_ceiling",
    "dsr_pvalue",
    "n_trials_used",
})
UNMAPPED_VERDICT_FIELDS: frozenset[str] = frozenset({
    "candidate_id",
    "archetype_id",
    "pair",
    "timeframe",
    "tier",
    "windows_passed",
    "windows_total",
    "total_trades",
    "mean_sharpe",
    "mean_profit_factor",
    "mean_win_rate",
    "max_drawdown",
    "cost_sensitivity",
    "spread_pips",
    "commission_per_lot_usd",
    "slippage_pips",
    "go_nogo",
    "reason",
    "ran_at",
    "bridge_error",
})


# ── 1. verdict_to_axes_mapping_matches_spec_4_3_to_4_5 ─────────────────────


def test_adapter_emits_exactly_the_spec_7_2_validity_set() -> None:
    """Emitted keys == VERDICT_VALIDITY_COLUMNS, all live ScorecardRow fields.

    Nothing invented, nothing dropped: the adapter's surface is the §7.2.1
    Validity subset (NEW columns + the two REUSED stamps + schema marker),
    and every name exists on the live dataclass.
    """
    cols = verdict_validity_columns(_verdict())
    assert set(cols) == set(VERDICT_VALIDITY_COLUMNS)
    row_fields = {f.name for f in dc_fields(ScorecardRow)}
    assert set(VERDICT_VALIDITY_COLUMNS) <= row_fields
    # The REUSED stamps are part of the canonical columns; the rest are the
    # I2 axis columns (not in SCORECARD_ROW_COLUMNS until the header
    # extension lands post footer-repair).
    assert {"dsr_pvalue", "n_trials_cell"} <= set(SCORECARD_ROW_COLUMNS)


def test_pbo_present_maps_to_spec_4_5_fields() -> None:
    """PBO present → pbo_value/tier/cause/source per §4.5 + §5.2 vocabulary."""
    for pbo, tier in ((0.21, "PROMOTE"), (0.35, "CONDITIONAL"), (0.50, "REJECT")):
        cols = verdict_validity_columns(_verdict(pbo_score=pbo, pbo_tier_ceiling="B"))
        assert cols["pbo_value"] == pbo
        assert cols["pbo_tier"] == tier  # §5.2 boundary: 0.50 → REJECT (adapter path)
        assert cols["pbo_absent_cause"] == PBO_ABSENT_CAUSE_PRESENT
        assert cols["validity_source"] == "cscv"
        assert cols["pbo_ci_lower"] is None and cols["pbo_ci_upper"] is None
        assert cols["validity_schema_version"] == "1.0"


def test_dsr_pvalue_travels_with_m4_computed_guard() -> None:
    """§4.6a / §8 M4: the raw p-value travels; 1.0 classifies not-computed."""
    cols = verdict_validity_columns(_verdict(dsr_pvalue=0.012))
    assert cols["dsr_pvalue"] == 0.012
    assert cols["dsr_pvalue_computed"] is True
    assert cols["dsr_pvalue_computed"] == classify_dsr_pvalue(0.012)

    legacy = verdict_validity_columns(_verdict(dsr_pvalue=1.0))
    assert legacy["dsr_pvalue"] == 1.0  # raw value never rewritten
    assert legacy["dsr_pvalue_computed"] is False

    # The REUSED column stamps onto the row; the guard column explains it.
    stamped = row_with_validation_verdict(_row(), _verdict(dsr_pvalue=1.0))
    assert stamped.dsr_pvalue == 1.0
    assert stamped.dsr_pvalue_computed is False


def test_n_trials_used_maps_to_reused_n_trials_cell() -> None:
    """§4.5 ``n_trials_cell`` source is ``ValidationVerdict.n_trials_used``."""
    cols = verdict_validity_columns(_verdict(n_trials_used=12))
    assert cols["n_trials_cell"] == 12
    stamped = row_with_validation_verdict(_row(), _verdict(n_trials_used=9))
    assert stamped.n_trials_cell == 9


def test_every_verdict_field_is_read_or_explicitly_unmapped() -> None:
    """Full accounting: no verdict field is silently mapped OR silently added.

    The unmapped 20 carry their spec dispositions: ``tier`` (A/B/C/…) is
    consumed at the §6.3 gate, never an axis column; WF aggregates
    (windows/sharpe/PF/win-rate/DD/trades) have no §4.3-4.5 row; the cost
    snapshot belongs to the cost-venue columns (card 4681d023), and
    ``cost_sensitivity`` — §4.5 names it a *sibling* that "travels in the
    scorecard as its own column", but §7.2 defines NO such column and I2
    pinned the schema delta, so it stays on the verdict (future card, not
    invented here); ``ran_at`` is wall-clock and §8 M9 forbids timestamps
    inside the axis block; diagnostics stay diagnostics.  Moving a field
    between the sets without a spec amendment fails here.
    """
    verdict_fields = {f.name for f in dc_fields(ValidationVerdict)}
    assert verdict_fields == ADAPTER_READ_FIELDS | UNMAPPED_VERDICT_FIELDS
    assert not (ADAPTER_READ_FIELDS & UNMAPPED_VERDICT_FIELDS)
    # And the unmapped set never leaks into the emitted columns.
    emitted = set(verdict_validity_columns(_verdict()))
    assert not (UNMAPPED_VERDICT_FIELDS & emitted)


def test_no_invented_semantics_for_absent_axes() -> None:
    """Verdicts carry NO signal/meta producers → those columns stay None.

    §4.3/§4.4 producers (ConfidenceEngine / CalibratedMetaClassifier) are
    not wired by I3; §5.1 forbids representing their absence as 0.0.  The
    zero-fill defect class is pinned here: every Signal/Meta column and
    every no-source Validity column is None on a stamped row.
    """
    stamped = row_with_validation_verdict(_row(), _verdict())
    for name in (
        "signal_final_score_last",
        "signal_final_score_mean_unblocked",
        "signal_strategy_score_last",
        "signal_confluence_boost_last",
        "signal_gates_passed_last",
        "signal_gates_failed_last",
        "signal_blocked_last",
        "signal_block_reason_last",
        "signal_block_rate",
        "n_signals_scored",
        "n_signals_blocked",
        "n_missing_signal",
        "n_missing_meta",
        "meta_probability_mean",
        "meta_probability_p10",
        "meta_brier_score",
        "meta_n_trades_scored",
        "primary_confidence_mean",
        "pbo_ci_lower",
        "pbo_ci_upper",
        "dsr_value",
        "cpcv_n_paths",
    ):
        assert getattr(stamped, name) is None, (
            f"{name} must stay None (§5.1 Absent) — zero-fill is a defect"
        )
    assert stamped.pbo_value is None  # Absent, not 0.0


# ── 2. missing_data_uses_sentinels_not_zero_fill ───────────────────────────


def test_pbo_absent_routes_cause_never_zero_fill() -> None:
    """§4.6d routing: 'N/A' → NOT_OPTUNA_DERIVED; NOT_APPLICABLE → trials."""
    cols = verdict_validity_columns(_verdict(pbo_score=None, pbo_tier_ceiling="N/A"))
    assert cols["pbo_value"] is None
    assert cols["pbo_tier"] == NOT_APPLICABLE
    assert cols["pbo_absent_cause"] == PBO_ABSENT_CAUSE_NOT_OPTUNA_DERIVED
    assert cols["validity_source"] == NOT_APPLICABLE

    cols2 = verdict_validity_columns(
        _verdict(pbo_score=None, pbo_tier_ceiling=NOT_APPLICABLE)
    )
    assert cols2["pbo_absent_cause"] == PBO_ABSENT_CAUSE_INSUFFICIENT_TRIALS
    assert cols2["pbo_tier"] == NOT_APPLICABLE
    assert cols2["validity_source"] == NOT_APPLICABLE

    # The routing function itself agrees (single source).
    assert (
        pbo_absent_cause_for(pbo_present=False, pbo_tier_ceiling="N/A")
        == PBO_ABSENT_CAUSE_NOT_OPTUNA_DERIVED
    )
    assert (
        pbo_absent_cause_for(pbo_present=True, pbo_tier_ceiling="whatever")
        == PBO_ABSENT_CAUSE_PRESENT
    )


def test_pbo_absent_without_known_ceiling_fails_loud() -> None:
    """§5.1: an Absent value without a determinable cause must FAIL, not render."""
    with pytest.raises(ValueError, match="no known absence sentinel"):
        pbo_absent_cause_for(pbo_present=False, pbo_tier_ceiling="SURPRISE")
    with pytest.raises(ValueError, match="no known absence sentinel"):
        verdict_validity_columns(_verdict(pbo_score=None, pbo_tier_ceiling="SURPRISE"))


def test_reject_path_verdict_stamps_sentinels_end_to_end() -> None:
    """A defaults-only (REJECT-shaped) verdict stamps ALL-M1-default axes.

    This is the failure-path verdict shape ``ValidationRunner._reject``
    emits (everything defaulted).  Wiring it must produce a row whose
    axis block is pure sentinel — never 0.0 / false confidence.
    """
    reject = ValidationVerdict(
        candidate_id="dead",
        archetype_id="srmr",
        pair="USDJPY",
        timeframe="H1",
        tier="REJECT",
        reason="WF raised: Boom",
    )
    stamped = row_with_validation_verdict(_row(), reject)
    assert stamped.pbo_value is None
    assert stamped.pbo_tier == NOT_APPLICABLE
    assert stamped.pbo_absent_cause == PBO_ABSENT_CAUSE_NOT_OPTUNA_DERIVED
    assert stamped.validity_source == NOT_APPLICABLE
    assert stamped.dsr_pvalue == 1.0  # the raw legacy default travels…
    assert stamped.dsr_pvalue_computed is False  # …and M4 flags it not-computed
    assert stamped.dsr_computed is None  # no DSR-value adjudication attached
    assert stamped.n_trials_cell == 0
    assert stamped.validity_schema_version == "1.0"


# ── 3. pbo_tier_out_of_domain_validated ────────────────────────────────────


def test_pbo_tier_validates_out_of_domain_inputs() -> None:
    """Card bea64eb3 edge case 5: negative / >1 PBO raises, never tiers.

    Silently routing -0.2 through ``pbo < 0.30`` would label the defect
    PROMOTE; §4.5 units make [0.0, 1.0] the domain.  NaN fails the range
    test and raises too.  In-domain boundaries stay green.
    """
    assert pbo_tier(0.0) == "PROMOTE"
    assert pbo_tier(1.0) == "REJECT"
    for bad in (-0.01, -1.0, 1.0001, 1.5, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="out of domain"):
            pbo_tier(bad)


def test_adapter_routes_out_of_domain_verdict_pbo() -> None:
    """Out-of-domain PBO reaching the adapter raises — it is never tiered.

    A producer bug surfaces as a loud failure at the wiring seam (and from
    ``row_with_validation_verdict``), not as a silent PROMOTE/REJECT label
    on a scorecard row.
    """
    for bad in (-0.2, 1.2):
        verdict = _verdict(pbo_score=bad, pbo_tier_ceiling="B")
        with pytest.raises(ValueError, match="out of domain"):
            verdict_validity_columns(verdict)
        with pytest.raises(ValueError, match="out of domain"):
            row_with_validation_verdict(_row(), verdict)


# ── 4. stamping mechanics ──────────────────────────────────────────────────


def test_stamping_copies_and_never_mutates_the_input_row() -> None:
    """Rin LOW-2 lesson: callers may share row objects; stamping copies."""
    original = _row()
    stamped = row_with_validation_verdict(original, _verdict())
    assert stamped is not original
    assert original.dsr_pvalue is None  # untouched
    assert original.pbo_tier == NOT_APPLICABLE
    assert original.validity_schema_version == "0"  # still legacy
    assert stamped.dsr_pvalue == 0.012
    assert stamped.validity_schema_version == "1.0"


def test_stamping_refuses_attested_rows() -> None:
    """The BH-FDR verdict is the ranking authority (§6.1) — never clobbered."""
    attested = replace(_row(), dsr_pvalue=0.01, fdr_qvalue=0.02, rank=1)
    with pytest.raises(ValueError, match="attested row"):
        row_with_validation_verdict(attested, _verdict())


def test_wiring_is_additive_columns_only() -> None:
    """§6.1 / :368-370: wired rows gain columns; nothing ranking-relevant moves.

    The gate path (rank / BH verdict columns / ordering attestation) is
    inert under wiring: rank stays 0, the verdict columns stay unset, and
    the scorecard still REFUSES to present an ordering (I4b pre-guard,
    spec :618-620 — GO must not become unclaimable, and no unattested
    ordering may appear merely because validity data exists).
    """
    stamped = row_with_validation_verdict(_row(), _verdict())
    assert stamped.rank == 0
    assert stamped.fdr_qvalue is None
    assert stamped.bh_rejected is None
    assert stamped.n_trials_selection is None
    assert not stamped.is_statistically_ranked
    sc = Scorecard(rows=[stamped, _row()], meta={})
    assert ranking_ordering_statement(sc) == NO_RANKING_STATEMENT
    # The wired tier vocabulary is inert: NOT_APPLICABLE is not a gate word.
    assert stamped.pbo_tier == NOT_APPLICABLE
    assert stamped.pbo_tier not in {"PROMOTE", "CONDITIONAL", "REJECT"}


def test_wiring_never_references_the_verdict_gate_module() -> None:
    """AST guard: scoring/ + scorecard wiring do not touch the I4b gate.

    ``verdict_eligible``/``decide_verdict`` live in
    ``reports/tournament/ingest_and_verdict.py`` and are owned by card I4b
    (spec §7.4).  Pre-I4b, NOTHING in the wiring may pre-bind pbo_tier
    into the gate — the exact "cannot quietly make GO unclaimable" failure
    §7.4 names.  AST walk, not grep: docstrings don't count.
    """
    gate_identifiers = {"verdict_eligible", "decide_verdict", "ingest_and_verdict"}
    targets = sorted((_REPO_ROOT / "src" / "forex_bot" / "scoring").glob("*.py"))
    targets.append(_REPO_ROOT / "src" / "tournament" / "scorecard.py")
    assert len(targets) >= 2
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        seen: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                seen.add(node.id)
            elif isinstance(node, ast.Attribute):
                seen.add(node.attr)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    seen.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    seen.add(alias.asname or alias.name.split(".")[0])
                    if node.module:
                        seen.add(node.module.split(".")[0])
        hits = gate_identifiers & seen
        assert not hits, f"{path.name} references the I4b gate surface: {sorted(hits)}"


def test_axis_block_is_reproducible_ignoring_wall_clock() -> None:
    """§8 M9: identical axis columns for identical inputs, ran_at aside.

    ``ValidationVerdict.ran_at`` is wall-clock; the adapter never reads it,
    so two verdicts differing only in ``ran_at`` stamp identical columns —
    no timestamp can sneak into the axis block.
    """
    v1 = _verdict(ran_at="2026-11-16T00:00:00+00:00")
    v2 = _verdict(ran_at="1999-12-31T23:59:59+00:00")
    assert verdict_validity_columns(v1) == verdict_validity_columns(v2)


def test_verdict_method_matches_the_single_mapping() -> None:
    """``ValidationVerdict.validity_columns()`` is the same single mapping."""
    v = _verdict()
    assert v.validity_columns() == verdict_validity_columns(v)
    row_fields = {f.name for f in dc_fields(ScorecardRow)}
    assert set(v.validity_columns()) <= row_fields  # schema drift fails here


# ── 5. end-to-end: live ValidationRunner → verdict → stamped row ──────────


def _bars(n: int = 1200, seed: int = 7) -> list:
    """Deterministic synthetic hourly bars (mirrors the runner test fixture)."""
    import random

    from backtest.engine import Bar

    rng = random.Random(seed)  # noqa: S311 — test fixture, not crypto
    start = datetime(2025, 1, 2, tzinfo=timezone.utc)
    bars: list[Bar] = []
    price = 1.1000
    for i in range(n):
        ret = rng.gauss(0.0005, 0.0020)
        new_close = price * (1.0 + ret)
        high = max(price, new_close) * (1.0 + abs(rng.gauss(0, 0.0005)))
        low = min(price, new_close) * (1.0 - abs(rng.gauss(0, 0.0005)))
        bars.append(
            Bar(
                time=start + timedelta(hours=i),
                open=price,
                high=high,
                low=low,
                close=new_close,
                volume=1000.0,
            )
        )
        price = new_close
    return bars


def test_runner_verdict_stamps_rows_end_to_end() -> None:
    """Full seam: ValidationRunner.run_batch → verdict → stamped rows.

    Two candidates in one cell with explicit trial_returns: the first PBO
    computation is INSUFFICIENT_TRIALS (matrix <2 columns), the second is
    PBO_PRESENT via CSCV.  Both stamp sentinel-disciplined rows; the live
    verdict surface (``pbo_tier_ceiling`` sentinels) drives the §4.6d
    routing exactly as the unit-level tests pinned.
    """
    runner = ValidationRunner()
    template = _ParametricTemplate()
    bars = _bars()
    trial_a = np.array([0.001, -0.0005, 0.0008, 0.0011, -0.0003] * 200, dtype=float)
    trial_b = np.array([-0.0004, 0.0009, -0.0007, 0.0013, 0.0001] * 200, dtype=float)
    candidates = [
        CandidateSpec(
            candidate_id="trial_a",
            template=template,
            params={"roc_period": 14, "adx_min": 20.0},
            bars=bars,
            pair="EURUSD",
            timeframe="H1",
            trial_returns=trial_a,
        ),
        CandidateSpec(
            candidate_id="trial_b",
            template=template,
            params={"roc_period": 18, "adx_min": 24.0},
            bars=bars,
            pair="EURUSD",
            timeframe="H1",
            trial_returns=trial_b,
        ),
    ]
    verdicts = runner.run_batch(candidates)
    by_id = {v.candidate_id: v for v in verdicts}

    # Candidate A: sole trial in the cell → PBO absent, cause routed.
    v_a = by_id["trial_a"]
    assert v_a.pbo_score is None
    assert v_a.pbo_tier_ceiling == "NOT_APPLICABLE"
    row_a = row_with_validation_verdict(_row(), v_a)
    assert row_a.pbo_value is None
    assert row_a.pbo_tier == NOT_APPLICABLE
    assert row_a.pbo_absent_cause == PBO_ABSENT_CAUSE_INSUFFICIENT_TRIALS
    assert row_a.validity_source == NOT_APPLICABLE
    assert row_a.n_trials_cell == v_a.n_trials_used
    assert row_a.validity_schema_version == "1.0"

    # Candidate B: 2-trial CSCV matrix → real PBO, tiered by §5.2.
    v_b = by_id["trial_b"]
    assert v_b.pbo_score is not None
    row_b = row_with_validation_verdict(_row(), v_b)
    assert row_b.pbo_value == float(v_b.pbo_score)
    assert row_b.pbo_tier == pbo_tier(float(v_b.pbo_score))
    assert row_b.pbo_tier in {"PROMOTE", "CONDITIONAL", "REJECT"}
    assert row_b.pbo_absent_cause == PBO_ABSENT_CAUSE_PRESENT
    assert row_b.validity_source == "cscv"
    assert row_b.dsr_pvalue == v_b.dsr_pvalue
    assert row_b.dsr_pvalue_computed == classify_dsr_pvalue(v_b.dsr_pvalue)
    # The stamped rows still refuse to present an ordering (§6.1 additive-only).
    sc = Scorecard(rows=[row_a, row_b], meta={})
    assert ranking_ordering_statement(sc) == NO_RANKING_STATEMENT
