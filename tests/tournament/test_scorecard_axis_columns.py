"""Slice I2 acceptance tests — ScorecardRow axis columns (1:1 mapping coverage).

Normative source: docs/specs/confidence-unification-scoring-abstraction.md
§7.2 (schema delta), §7.2.1 (axis-to-column 1:1 coverage table, Rin C3),
M1 (:491 — every new field defaults None / "NOT_APPLICABLE"), M2 (distinct
vocabulary types, not ``str``), plus the card c01c9d27 BQES checklist edge
cases and the I1 review carry-forwards
(data/build-rin-reports/ayumi-7658fee3-r1.md):

* NOT_APPLICABLE serializes as the literal string through ``asdict()``
  (I1 ``Literal`` aliases are runtime strings) — carry-forward (b).
* ``dsr_computed`` ``None`` semantics are DECIDED here and pinned: ``None``
  = "no DSR adjudication attached to this row yet", deliberately distinct
  from ``False`` = "adjudicated: not computed" — carry-forward (c).
* ``tests/scoring/__init__.py`` absence is OUT OF SCOPE for I2 (no files
  added under ``tests/scoring/``) — noted for I3, per the dispatch.

Byte-parity across the I2 change itself is proven by the companion golden
test (tests/tournament/test_scorecard_golden_parity.py); this file proves
the mapping and the default discipline.

Tests write only to pytest ``tmp_path`` — never to ``data/`` or any
absolute workspace path.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from dataclasses import fields as dc_fields
from typing import get_args

from scoring import unified_score
from scoring.unified_score import NOT_APPLICABLE, TierLabel, ValiditySource
from tournament.scorecard import SCORECARD_ROW_COLUMNS, ScorecardRow

# ── Spec §7.2.1 axis-to-column table (column-level granularity) ────────────
# (axis, §4 spec field, §7.2 column, status).  Two table rows expand to two
# columns ("pbo_ci_lower / pbo_ci_upper", "dsr (§4.6c)", the count rows, the
# exclusion rows), so 27 spec rows yield 31 column entries — 29 NEW + 2
# REUSED.
AXIS_COLUMN_MAPPING: tuple[tuple[str, str, str, str], ...] = (
    ("Signal", "final_score (last)", "signal_final_score_last", "NEW"),
    ("Signal", "final_score (mean, unblocked)", "signal_final_score_mean_unblocked", "NEW"),
    ("Signal", "strategy_score", "signal_strategy_score_last", "NEW"),
    ("Signal", "confluence_boost", "signal_confluence_boost_last", "NEW"),
    ("Signal", "gates_passed", "signal_gates_passed_last", "NEW"),
    ("Signal", "gates_failed", "signal_gates_failed_last", "NEW"),
    ("Signal", "blocked", "signal_blocked_last", "NEW"),
    ("Signal", "block_reason", "signal_block_reason_last", "NEW"),
    ("Signal", "block rate (§5.3)", "signal_block_rate", "NEW"),
    ("Signal", "scored/blocked counts", "n_signals_scored", "NEW"),
    ("Signal", "scored/blocked counts", "n_signals_blocked", "NEW"),
    ("Signal", "exclusion counts (§5.3)", "n_missing_signal", "NEW"),
    ("Signal", "exclusion counts (§5.3)", "n_missing_meta", "NEW"),
    ("Meta", "meta_probability_mean", "meta_probability_mean", "NEW"),
    ("Meta", "meta_probability_p10", "meta_probability_p10", "NEW"),
    ("Meta", "n_trades_scored", "meta_n_trades_scored", "NEW"),
    ("Meta", "brier_score", "meta_brier_score", "NEW"),
    ("Meta", "primary_confidence_mean", "primary_confidence_mean", "NEW"),
    ("Validity", "pbo", "pbo_value", "NEW"),
    ("Validity", "pbo_ci_lower / pbo_ci_upper", "pbo_ci_lower", "NEW"),
    ("Validity", "pbo_ci_lower / pbo_ci_upper", "pbo_ci_upper", "NEW"),
    ("Validity", "pbo_tier", "pbo_tier", "NEW"),
    ("Validity", "absent cause (§4.6d)", "pbo_absent_cause", "NEW"),
    ("Validity", "validity_source", "validity_source", "NEW"),
    ("Validity", "dsr (§4.6c)", "dsr_value", "NEW"),
    ("Validity", "dsr (§4.6c)", "dsr_computed", "NEW"),
    ("Validity", "dsr_pvalue", "dsr_pvalue", "REUSED"),
    ("Validity", "computed guard for the above", "dsr_pvalue_computed", "NEW"),
    ("Validity", "n_trials_cell", "n_trials_cell", "REUSED"),
    ("Validity", "cpcv_n_paths", "cpcv_n_paths", "NEW"),
    ("Validity", "schema marker", "validity_schema_version", "NEW"),
)

#: The pre-existing ScorecardRow fields (schema before I2) — the legacy 16.
#: LITERAL, not derived from SCORECARD_ROW_COLUMNS: the I3 header migration
#: (card bea64eb3 round-2, footer repair approved) extended the canonical
#: header to the full 45-key tuple, so the legacy surface is pinned
#: independently of it.
LEGACY_ROW_COLUMNS: frozenset[str] = frozenset({
    "strategy_id",
    "symbol",
    "timeframe",
    "return_pct",
    "max_dd_pct",
    "daily_dd_breaches",
    "total_dd_breaches",
    "trade_count",
    "source",
    "cost_modeled",
    "rank",
    "dsr_pvalue",
    "fdr_qvalue",
    "bh_rejected",
    "n_trials_cell",
    "n_trials_selection",
})

#: Columns declared NEW by the spec table.
NEW_COLUMNS: frozenset[str] = frozenset(
    col for (_axis, _field, col, status) in AXIS_COLUMN_MAPPING if status == "NEW"
)

#: Spec fields the mapping REUSES from the pre-existing schema (never
#: redeclared — §7.2 code block comment).
REUSED_COLUMNS: frozenset[str] = frozenset(
    col for (_axis, _field, col, status) in AXIS_COLUMN_MAPPING if status == "REUSED"
)

#: Fields defaulting to ``None`` (M1: everything except the three typed/
#: str sentinels + the schema marker).
NONE_DEFAULT_COLUMNS: frozenset[str] = NEW_COLUMNS - {
    "pbo_tier",
    "validity_source",
    "pbo_absent_cause",
    "validity_schema_version",
}


def _legacy_kwargs() -> dict:
    """Constructor arguments exactly as a pre-I2 caller would pass them."""
    return dict(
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


def _legacy_to_dict_fixture() -> dict:
    """The pinned pre-I2 ``to_dict()`` output for ``_legacy_kwargs()``.

    Byte-for-byte the dict a legacy dict-equality fixture would hold (the
    82b40a95-era schema: 16 keys, defaults included).
    """
    return {
        "strategy_id": "srmr_plus",
        "symbol": "USDJPY",
        "timeframe": "H1",
        "return_pct": 1.5,
        "max_dd_pct": 2.0,
        "daily_dd_breaches": 0,
        "total_dd_breaches": 0,
        "trade_count": 2,
        "source": "synthetic",
        "cost_modeled": True,
        "rank": 0,
        "dsr_pvalue": None,
        "fdr_qvalue": None,
        "bh_rejected": None,
        "n_trials_cell": None,
        "n_trials_selection": None,
    }


# ── 1. axis_column_mapping_is_one_to_one (spec §7.2.1, Rin C3) ─────────────


def test_axis_column_mapping_is_one_to_one() -> None:
    """Every §4 axis field maps to exactly one column and vice versa.

    Forward direction: each mapping row's column exists on ``ScorecardRow``
    exactly once (as a dataclass field, or as a REUSED pre-existing field).
    Reverse direction: every ``ScorecardRow`` field is either a legacy
    column or a NEW mapping column — no field may exist outside the table,
    and no NEW column may appear twice in the table.  Any asymmetric
    addition to either side fails this test (checklist edge case 1).
    """
    row_fields = {f.name for f in dc_fields(ScorecardRow)}

    # Forward: every table column is a real field.
    table_columns = [col for (_a, _f, col, _s) in AXIS_COLUMN_MAPPING]
    missing = [col for col in table_columns if col not in row_fields]
    assert not missing, f"mapping names columns missing from ScorecardRow: {missing}"

    # Forward: every NEW column appears exactly once in the table (the
    # duplicated §4 fields — CI bounds, dsr pair, counts — expand to
    # DISTINCT columns, so column-level duplicates are drift, not detail).
    dupes = sorted({c for c in table_columns if table_columns.count(c) > 1})
    assert not dupes, f"columns mapped more than once: {dupes}"

    # Reverse: every field is legacy or NEW-table; nothing outside.
    unmapped = sorted(row_fields - LEGACY_ROW_COLUMNS - NEW_COLUMNS)
    assert not unmapped, f"ScorecardRow fields outside the §7.2.1 table: {unmapped}"

    # REUSED fields must exist AND must not be redeclared as NEW.
    assert REUSED_COLUMNS <= row_fields, "REUSED column missing from ScorecardRow"
    assert not (REUSED_COLUMNS & NEW_COLUMNS), "REUSED column redeclared as NEW"

    # Coverage arithmetic: 27 spec rows -> 31 column entries = 29 NEW + 2 REUSED.
    assert len(AXIS_COLUMN_MAPPING) == 31
    assert len(NEW_COLUMNS) == 29
    assert REUSED_COLUMNS == {"dsr_pvalue", "n_trials_cell"}


def test_reused_fields_keep_their_legacy_types_and_defaults() -> None:
    """REUSED columns are untouched by I2 (spec §7.2 comment: not redeclared).

    ``dsr_pvalue`` and ``n_trials_cell`` keep their pre-I2 ``None`` default —
    the I1 ``ValidityAxis`` fields with the same names are producer-side
    records, not replacements for the scorecard columns.
    """
    by_name = {f.name: f for f in dc_fields(ScorecardRow)}
    assert by_name["dsr_pvalue"].default is None
    assert by_name["n_trials_cell"].default is None
    assert by_name["dsr_pvalue"].type == "float | None"
    assert by_name["n_trials_cell"].type == "int | None"


# ── 2. new_fields_default_non_applicable (M1 :491, checklist edge case 3) ──


def test_new_fields_default_none_or_not_applicable() -> None:
    """Constructing ScorecardRow with no new-field args yields the M1 defaults."""
    row = ScorecardRow(**_legacy_kwargs())

    for name in NONE_DEFAULT_COLUMNS:
        assert getattr(row, name) is None, f"{name} must default to None (M1)"
    assert row.pbo_tier == "NOT_APPLICABLE"
    assert row.validity_source == "NOT_APPLICABLE"
    assert row.pbo_absent_cause == "PBO_PRESENT"  # §4.6d / M5
    assert row.validity_schema_version == "0"  # legacy row, never inferred

    # The tier/source defaults ARE the I1 sentinel object (one vocabulary,
    # one source of truth — not a re-typed copy).
    assert row.pbo_tier is unified_score.NOT_APPLICABLE
    assert row.validity_source is unified_score.NOT_APPLICABLE


def test_legacy_constructor_and_to_dict_are_unchanged() -> None:
    """A pre-I2 constructor call behaves exactly as before (M1).

    The legacy-16 projection of ``to_dict()`` equals the pinned pre-I2 dict
    exactly — dict-equality fixtures keyed on the legacy schema keep passing
    (checklist edge case 3).  Key *sets* grew (asdict() is total); the
    golden-parity test proves every legacy key/value pair is byte-identical,
    and this test proves a legacy fixture compares equal on the legacy keys.
    """
    legacy_fixture = _legacy_to_dict_fixture()
    row = ScorecardRow(**_legacy_kwargs())
    d = row.to_dict()

    assert {k: d[k] for k in legacy_fixture} == legacy_fixture
    # The legacy key set is exactly preserved (no legacy key renamed/lost).
    assert set(legacy_fixture) == LEGACY_ROW_COLUMNS
    # asdict() remains the total serializer (16 legacy + 29 new keys).
    assert set(d) == LEGACY_ROW_COLUMNS | NEW_COLUMNS
    assert len(d) == 45


def test_scorecard_row_columns_header_is_the_i3_canonical_45() -> None:
    """SCORECARD_ROW_COLUMNS is the full 45-key §7.2 schema, declared order.

    I2 deliberately kept this header at the legacy 16-tuple (additive-only
    slice; byte parity included the rendered "columns" header).  The
    canonical header migration was gated on the test_harness.py footer
    repair; with that approved and applied (card bea64eb3 round-2), the
    header is the full ScorecardRow schema in dataclass declaration order
    — the exact key sequence ``asdict()`` emits.  The legacy 16-key surface
    stays pinned independently (the literal LEGACY_ROW_COLUMNS set above)
    for the byte-parity contract.
    """
    assert SCORECARD_ROW_COLUMNS == (
        "strategy_id",
        "symbol",
        "timeframe",
        "return_pct",
        "max_dd_pct",
        "daily_dd_breaches",
        "total_dd_breaches",
        "trade_count",
        "source",
        "cost_modeled",
        "rank",
        "dsr_pvalue",
        "fdr_qvalue",
        "bh_rejected",
        "n_trials_cell",
        "n_trials_selection",
        # ── SignalAxis (§4.3 → §7.2) ──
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
        # ── MetaAxis (§4.4 → §7.2) ──
        "meta_probability_mean",
        "meta_probability_p10",
        "meta_brier_score",
        "meta_n_trades_scored",
        "primary_confidence_mean",
        # ── ValidityAxis (§4.5 + §4.6 → §7.2) ──
        "pbo_value",
        "pbo_ci_lower",
        "pbo_ci_upper",
        "pbo_tier",
        "pbo_absent_cause",
        "validity_source",
        "dsr_value",
        "dsr_computed",
        "dsr_pvalue_computed",
        "cpcv_n_paths",
        # schema marker (§7.3)
        "validity_schema_version",
    )
    assert len(SCORECARD_ROW_COLUMNS) == 45
    # The header is the dataclass schema, field-for-field, in declaration
    # order — the rendered JSON "columns" header cannot drift from the rows.
    assert SCORECARD_ROW_COLUMNS == tuple(f.name for f in dc_fields(ScorecardRow))
    # The header is exactly legacy ∪ NEW (nothing else snuck in), and the
    # legacy 16 are its declared prefix (declaration-order guarantee).
    assert set(SCORECARD_ROW_COLUMNS) == LEGACY_ROW_COLUMNS | NEW_COLUMNS
    assert frozenset(SCORECARD_ROW_COLUMNS[:16]) == LEGACY_ROW_COLUMNS


# ── 3. typed vocabularies (M2) ──────────────────────────────────────────────


def test_tier_and_source_are_distinct_types_not_str() -> None:
    """pbo_tier/validity_source carry the I1 Literal aliases, not ``str`` (M2)."""
    by_name = {f.name: f for f in dc_fields(ScorecardRow)}
    # Under `from __future__ import annotations` the dataclass stores the
    # annotation source text — pin the exact names so a silent widening to
    # ``str`` cannot slip through.
    assert by_name["pbo_tier"].type == "TierLabel"
    assert by_name["validity_source"].type == "ValiditySource"
    assert by_name["pbo_absent_cause"].type == "str"
    # Distinct vocabularies from the I1 module, each including the sentinel.
    assert get_args(TierLabel) == ("PROMOTE", "CONDITIONAL", "REJECT", "NOT_APPLICABLE")
    assert get_args(ValiditySource) == ("cscv", "cpcv", "NOT_APPLICABLE")
    assert NOT_APPLICABLE in get_args(TierLabel)
    assert NOT_APPLICABLE in get_args(ValiditySource)


def test_axis_vocabulary_matches_i1_validity_axis_fields() -> None:
    """Every I1 ValidityAxis field has a §7.2.1 column destination.

    Cross-checks the column delta against the reviewed I1 record, applying
    the spec table's own renames (§7.2.1: ``pbo`` → ``pbo_value``;
    ``dsr`` (§4.6c) → ``dsr_value`` + ``dsr_computed``).  (Rin r1 LOW-1:
    ``cost_sensitivity`` is deliberately absent from ValidityAxis —
    correct-by-omission; do not add it.)
    """
    validity_axis_fields = {f.name for f in dc_fields(unified_score.ValidityAxis)}
    # I1 producer-side field name -> its §7.2.1 scorecard column.  Every
    # name absent from this map IS its own column name (spec table).
    I1_FIELD_TO_COLUMN = {"pbo": "pbo_value", "dsr": "dsr_value"}
    validity_columns = {
        col
        for (axis, _f, col, _s) in AXIS_COLUMN_MAPPING
        if axis == "Validity" and _s == "NEW"
    } | REUSED_COLUMNS
    uncovered = sorted(
        f for f in validity_axis_fields
        if I1_FIELD_TO_COLUMN.get(f, f) not in validity_columns
    )
    assert not uncovered, f"ValidityAxis fields with no §7.2.1 column: {uncovered}"
    # And the rename map stays honest: no I1 field collides with a column
    # name it was renamed AWAY from.
    assert not (validity_axis_fields & {"pbo_value", "dsr_value"})


def test_signal_meta_vocabulary_matches_i1_axis_fields() -> None:
    """Every I1 SignalAxis/MetaAxis field has a §7.2.1 column destination.

    I1 review carry-forward (LOW-2, card bea64eb3): the Signal/Meta mapping
    coverage is GENERATED from the live dataclasses — same discipline as
    ``test_axis_vocabulary_matches_i1_axis_fields`` for ValidityAxis — not
    transcribed by hand.  A field added to either axis without a §7.2.1
    destination fails here; a destination the dataclass no longer has
    fails too.
    """
    signal_fields = {f.name for f in dc_fields(unified_score.SignalAxis)}
    meta_fields = {f.name for f in dc_fields(unified_score.MetaAxis)}
    row_fields = {f.name for f in dc_fields(ScorecardRow)}

    # §7.2.1 Signal destinations: ``final_score`` expands to the two §5.3
    # outputs (last + mean-unblocked); every other field is the ``signal_``
    # ``_last`` prefix rule.  The aggregation-only columns (block rate,
    # scored/blocked/exclusion counts) are §5.3 table rows with no
    # SignalAxis field — covered by the §7.2.1 one-to-one test above.
    SIGNAL_FIELD_TO_COLUMNS = {
        "final_score": ("signal_final_score_last", "signal_final_score_mean_unblocked"),
        "strategy_score": ("signal_strategy_score_last",),
        "confluence_boost": ("signal_confluence_boost_last",),
        "gates_passed": ("signal_gates_passed_last",),
        "gates_failed": ("signal_gates_failed_last",),
        "blocked": ("signal_blocked_last",),
        "block_reason": ("signal_block_reason_last",),
    }
    META_FIELD_TO_COLUMNS = {
        "meta_probability_mean": ("meta_probability_mean",),
        "meta_probability_p10": ("meta_probability_p10",),
        "n_trades_scored": ("meta_n_trades_scored",),
        "brier_score": ("meta_brier_score",),
        "primary_confidence_mean": ("primary_confidence_mean",),
    }

    for axis, live_fields, table in (
        ("Signal", signal_fields, SIGNAL_FIELD_TO_COLUMNS),
        ("Meta", meta_fields, META_FIELD_TO_COLUMNS),
    ):
        uncovered = sorted(f for f in live_fields if f not in table)
        assert not uncovered, f"{axis}Axis fields with no §7.2.1 destination: {uncovered}"
        phantom = sorted(f for f in table if f not in live_fields)
        assert not phantom, f"{axis} table names fields absent from the live dataclass: {phantom}"
        for field, columns in table.items():
            for col in columns:
                assert col in row_fields, f"{col} missing from ScorecardRow"
                mapping_rows = [
                    (a, f, c, s)
                    for (a, f, c, s) in AXIS_COLUMN_MAPPING
                    if a == axis and c == col
                ]
                assert mapping_rows, f"{col} absent from the AXIS_COLUMN_MAPPING table"
                assert all(s == "NEW" for (_a, _f, _c, s) in mapping_rows), (
                    f"{col} must be a NEW §7.2.1 column"
                )

    # The §5.3 aggregation-only Signal columns are table-covered too (they
    # have no SignalAxis field; this pins their axis attribution).
    for col in (
        "signal_block_rate",
        "n_signals_scored",
        "n_signals_blocked",
        "n_missing_signal",
        "n_missing_meta",
    ):
        rows = [(a, s) for (a, _f, c, s) in AXIS_COLUMN_MAPPING if c == col]
        assert rows and all(a == "Signal" and s == "NEW" for a, s in rows), (
            f"{col} must be a NEW Signal-axis §7.2.1 row"
        )


# ── 4. sentinel serialization (I1 carry-forward b) ─────────────────────────


def test_sentinel_serializes_as_literal_string() -> None:
    """NOT_APPLICABLE/None flow through asdict()/json.dumps as JSON literals.

    I1 Literal aliases are runtime strings, so downstream JSON consumers see
    the stable ``"NOT_APPLICABLE"`` vocabulary — never enum reprs.
    """
    row = ScorecardRow(**_legacy_kwargs())
    d = asdict(row)
    assert d["pbo_tier"] == "NOT_APPLICABLE"
    assert d["validity_source"] == "NOT_APPLICABLE"
    assert d["pbo_absent_cause"] == "PBO_PRESENT"
    assert d["validity_schema_version"] == "0"
    assert d["pbo_value"] is None

    blob = json.dumps(d)
    assert '"pbo_tier": "NOT_APPLICABLE"' in blob
    assert '"validity_source": "NOT_APPLICABLE"' in blob
    assert '"pbo_value": null' in blob
    # Round-trip equality: the serialized row is JSON-stable.
    assert json.loads(blob) == json.loads(json.dumps(json.loads(blob)))


# ── 5. dsr_computed None semantics (I1 carry-forward c) ────────────────────


def test_dsr_computed_none_semantics_are_pinned() -> None:
    """``None`` = no adjudication attached; distinct from ``False``.

    Decision recorded for I2 (I1 r1 LOW-3 carry-forward): row-level
    ``dsr_computed`` only records what a producer attached — ``None`` is
    never auto-derived here (the M4 derivation lives in
    ``ValidityAxis.__post_init__`` at the producer, driven by
    ``classify_dsr_pvalue``).  ``False`` means a producer adjudicated
    "computed=False"; both serialize as distinct JSON literals.
    """
    row = ScorecardRow(**_legacy_kwargs())
    assert row.dsr_computed is None
    assert row.dsr_pvalue_computed is None
    assert row.dsr_computed is not False  # unknown ≠ known-not-computed

    from dataclasses import replace

    adjudicated = replace(row, dsr_value=0.21, dsr_computed=False, dsr_pvalue_computed=True)
    assert adjudicated.dsr_computed is False
    assert adjudicated.dsr_pvalue_computed is True
    blob = json.dumps(asdict(adjudicated))
    assert '"dsr_computed": false' in blob
    assert '"dsr_pvalue_computed": true' in blob

    # A producer that DID attach a measurement round-trips intact.
    measured = replace(row, dsr_value=0.21, dsr_computed=True, dsr_pvalue_computed=True)
    assert json.dumps(asdict(measured)).count('"dsr_computed": true') == 1


# ── 6. meta['ranking'] strict consumers (checklist edge case 4 / AC3) ──────


def test_meta_ranking_consumers_see_no_new_keys() -> None:
    """I2 adds NO keys to meta['ranking'] — strict key consumers are safe.

    The ranked path's meta vocabulary is pinned to the exact pre-I2 key set;
    the golden test additionally proves the whole meta subtree byte-identical
    against the pre-I2 fixture (no whitelist under meta).
    """
    from tournament.scorecard import (
        RANKING_METHOD_STATISTICAL,
        ranked_scorecard_from_selection_set,
        ranking_ordering_statement,
    )
    from forex_bot.factory.risk_adjusted_ranking import (
        SelectionSetRanking,
        SelectionSetScore,
    )

    def score(cell, cid, rank, p, q, bh_rej, bh_no, dsr):
        return SelectionSetScore(
            cell_key=cell,
            candidate_id=cid,
            rank=rank,
            p_value=p,
            q_value=q,
            bh_rejected=bh_rej,
            bh_reject=bh_no,
            dsr_pvalue=dsr,
            n_trials_cell=12,
            n_trials_selection=24,
            n_obs=360,
            observed_sr_per_bar=0.01,
            observed_sr_annual=2.52,
        )

    ranking = SelectionSetRanking(
        cells={
            ("srmr", "USDJPY", "H1"): [
                score(("srmr", "USDJPY", "H1"), "cand_a", 1, 0.004, 0.008, True, False, 0.012),
                score(("srmr", "USDJPY", "H1"), "cand_b", 2, 0.310, 0.620, False, False, 0.880),
            ]
        },
        n_trials=24,
        n_cells=1,
        alpha=0.10,
    )
    rows = [ScorecardRow(**_legacy_kwargs())]  # legacy row, I2 defaults on
    sc = ranked_scorecard_from_selection_set(ranking, rows_by_candidate_id={})

    assert set(sc.meta["ranking"]) == {
        "method",
        "n_trials",
        "n_cells",
        "n_candidates",
        "n_discoveries",
        "alpha",
        "order_key",
    }
    assert sc.meta["ranking"]["method"] == RANKING_METHOD_STATISTICAL
    # The attestation consumer works unchanged over rows carrying (defaulted)
    # I2 columns.
    assert "ranked by DSR + BH-FDR" in ranking_ordering_statement(sc)
    # Row verdict stamping (the replace() path) still fills the legacy
    # verdict columns — the I2 additions do not disturb the stamp.
    assert sc.rows[0].dsr_pvalue == 0.012
    assert sc.rows[0].pbo_tier == "NOT_APPLICABLE"
