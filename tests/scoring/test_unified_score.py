"""Slice I1 acceptance tests — scoring/unified_score.py core types.

Normative source: docs/specs/confidence-unification-scoring-abstraction.md
§4.2-4.6 (field lists), §5.1-5.3 (sentinels, tier vocabulary, block rate),
§8 M3/M4 (legacy-sentinel + predicate-reference guards), §9 I1 acceptance
table, plus the card 7658fee3 BQES checklist edge cases.

Tests write only to pytest ``tmp_path``; never to ``data/`` or any absolute
workspace path.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import FrozenInstanceError
from dataclasses import fields as dc_fields
from pathlib import Path
from typing import get_args

import pytest

from backtest.cpcv import CPCVPBOScore
from scoring import unified_score
from scoring.unified_score import (
    NOT_APPLICABLE,
    PBO_TIER_CONDITIONAL_MAX,
    PBO_TIER_PROMOTE_MAX,
    MetaAxis,
    SignalAxis,
    TierLabel,
    UnifiedCellScore,
    ValidityAxis,
    block_rate,
    classify_dsr_pvalue,
    pbo_tier,
)
from srf.pbo import PBOScore

# ── shared fixtures (plain helpers; cheap to build) ─────────────────────────


def _signal_axis() -> SignalAxis:
    return SignalAxis(
        final_score=0.71,
        strategy_score=0.65,
        confluence_boost=0.06,
        gates_passed=["spread", "session"],
        gates_failed=["atr_floor"],
        blocked=False,
        block_reason="",
    )


def _meta_axis() -> MetaAxis:
    return MetaAxis(
        meta_probability_mean=0.63,
        meta_probability_p10=0.51,
        n_trades_scored=214,
        brier_score=0.218,
        primary_confidence_mean=0.59,
    )


def _validity_axis(**overrides) -> ValidityAxis:
    kwargs: dict = {
        "pbo": 0.21,
        "pbo_ci_lower": 0.14,
        "pbo_ci_upper": 0.29,
        "pbo_tier": pbo_tier(0.21),
        "dsr": 0.12,
        "dsr_pvalue": 0.30,
        "n_trials_cell": 100,
        "cpcv_n_paths": 120,
        "validity_source": "cscv",
    }
    kwargs.update(overrides)
    return ValidityAxis(**kwargs)


def _cell() -> UnifiedCellScore:
    return UnifiedCellScore(
        signal_axis=_signal_axis(),
        meta_axis=_meta_axis(),
        validity_axis=_validity_axis(),
    )


_TIER_SEVERITY: dict[TierLabel, int] = {
    "PROMOTE": 0,
    "CONDITIONAL": 1,
    "REJECT": 2,
    "NOT_APPLICABLE": 3,  # §6.2 tier_rank position; never ordered in §5.1
}


# ── §5.2 / §9: pbo_tier vocabulary ──────────────────────────────────────────


class TestPboTierVocabulary:
    def test_pbo_tier_boundaries(self):
        """§9 I1 AC table, verbatim."""
        assert pbo_tier(0.0) == "PROMOTE"
        assert pbo_tier(0.299) == "PROMOTE"
        assert pbo_tier(0.30) == "CONDITIONAL"
        assert pbo_tier(0.499) == "CONDITIONAL"
        assert pbo_tier(0.50) == "REJECT"
        assert pbo_tier(0.501) == "REJECT"
        assert pbo_tier(1.0) == "REJECT"

    def test_pbo_tier_monotonic(self):
        """Severity never decreases as pbo increases (more overfit never
        improves the label)."""
        sweep = [i / 20 for i in range(21)] + [0.299, 0.30, 0.499, 0.50, 0.501]
        severities = [_TIER_SEVERITY[pbo_tier(p)] for p in sorted(sweep)]
        assert severities == sorted(severities)

    def test_pbo_tier_does_not_delegate(self):
        """0.50 must be REJECT although both legacy producer-level predicates
        return False there (strict ``>`` against a 0.5 default) — proof the
        unified function is not delegating to either of them (§5.2)."""
        assert pbo_tier(0.50) == "REJECT"
        legacy_cscv = PBOScore(
            pbo=0.5,
            logit=0.0,
            ci_lower=0.4,
            ci_upper=0.6,
            n_strategies=10,
            n_periods=5,
            n_combinations=10,
            n_blocks=2,
        )
        legacy_cpcv = CPCVPBOScore(
            pbo=0.5,
            n_paths=20,
            n_breaches=10,
            n_groups=5,
            k_test_groups=2,
            n_periods=5,
            n_strategies=10,
        )
        assert legacy_cscv.is_overfit() is False
        assert legacy_cpcv.is_overfit() is False

    def test_pbo_tier_missing_pbo_sentinel(self):
        """None → §5.1 NOT_APPLICABLE sentinel; never raises, never zero-fills."""
        assert pbo_tier(None) == "NOT_APPLICABLE"
        assert pbo_tier(None) == NOT_APPLICABLE

    def test_pbo_tier_vocabulary_full_mapping(self):
        """Every §5.2 vocabulary member is reachable, and only members are
        ever returned (incl. the NOT_APPLICABLE sentinel for missing PBO)."""
        vocabulary = set(get_args(TierLabel))
        assert vocabulary == {"PROMOTE", "CONDITIONAL", "REJECT", "NOT_APPLICABLE"}
        produced = {pbo_tier(p) for p in [0.0, 0.35, 0.9, None]}
        assert produced == vocabulary
        # Threshold constants are the spec-named single knobs.
        assert PBO_TIER_PROMOTE_MAX == 0.30
        assert PBO_TIER_CONDITIONAL_MAX == 0.50


# ── §5.3 / §9: block_rate ───────────────────────────────────────────────────


class TestBlockRate:
    def test_block_rate_direction(self):
        """C2 regression guard: all-pass ⇒ 0.0, all-fail ⇒ 1.0."""
        assert block_rate(["a", "b", "c"], []) == 0.0
        assert block_rate([], ["a", "b", "c"]) == 1.0

    def test_block_rate_zero_denominator(self):
        """Empty gates ⇒ None — pinned against both 0.0 and 1.0 (§5.3)."""
        result = block_rate([], [])
        assert result is None
        assert result != 0.0
        assert result != 1.0

    def test_block_rate_partial_counts_failures(self):
        """Formula pin: len(gates_failed) / (passed + failed)."""
        assert block_rate(["a", "b", "c"], ["d"]) == 0.25
        assert block_rate(["a", "b"], ["c", "d"]) == 0.5


# ── §4.2: frozen records ────────────────────────────────────────────────────


class TestFrozenDataclasses:
    def test_frozen_dataclasses_reject_mutation(self):
        """Every field of every I1 record raises FrozenInstanceError on
        assignment — mutation can never happen silently."""
        samples = [
            _signal_axis(),
            _meta_axis(),
            _validity_axis(),
            _cell(),
        ]
        for record in samples:
            for field in dc_fields(record):
                with pytest.raises(FrozenInstanceError):
                    setattr(record, field.name, None)

    def test_unified_cell_score_is_container_not_number(self):
        """G2: no single scalar named score/confidence/composite may exist on
        UnifiedCellScore, and it carries exactly the three §4.2 axes."""
        names = [f.name for f in dc_fields(UnifiedCellScore)]
        assert names == ["signal_axis", "meta_axis", "validity_axis"]
        for banned in ("score", "confidence", "composite"):
            assert banned not in names

    def test_axis_field_lists_match_spec(self):
        """Line-by-line drift guard: §4.3 / §4.4 / §4.5(+§4.6) field lists."""
        assert [f.name for f in dc_fields(SignalAxis)] == [
            "final_score",
            "strategy_score",
            "confluence_boost",
            "gates_passed",
            "gates_failed",
            "blocked",
            "block_reason",
        ]
        assert [f.name for f in dc_fields(MetaAxis)] == [
            "meta_probability_mean",
            "meta_probability_p10",
            "n_trades_scored",
            "brier_score",
            "primary_confidence_mean",
        ]
        assert [f.name for f in dc_fields(ValidityAxis)] == [
            "pbo",
            "pbo_ci_lower",
            "pbo_ci_upper",
            "pbo_tier",
            "dsr",
            "dsr_pvalue",
            "n_trials_cell",
            "cpcv_n_paths",
            "validity_source",
            # §4.6 additions
            "dsr_computed",
            "dsr_pvalue_computed",
            "pbo_absent_cause",
        ]

    def test_blocked_impostor_property_formula(self):
        """§4.3: the convenience guard MUST be ``blocked or final_score == 0.0``
        — never a bare read of either term alone."""
        assert _signal_axis().final_score_is_blocked_impostor is False
        blocked = SignalAxis(
            final_score=0.9,
            strategy_score=0.8,
            confluence_boost=0.1,
            gates_passed=[],
            gates_failed=["spread"],
            blocked=True,
            block_reason="spread gate",
        )
        assert blocked.final_score_is_blocked_impostor is True
        zero_unblocked = SignalAxis(
            final_score=0.0,
            strategy_score=0.5,
            confluence_boost=0.0,
            gates_passed=["spread"],
            gates_failed=[],
            blocked=False,
            block_reason="",
        )
        assert zero_unblocked.final_score_is_blocked_impostor is True


# ── §4.6(a) / §8 M4: legacy dsr_pvalue sentinel ─────────────────────────────


class TestLegacyDsrPvalueSentinel:
    def test_legacy_sentinel_classified_not_computed(self):
        """A ValidityAxis constructed with the retired legacy sentinel
        ``dsr_pvalue == 1.0`` classifies as NOT computed (M4) — stated here,
        not assumed away."""
        axis = _validity_axis(dsr_pvalue=1.0)
        assert axis.dsr_pvalue_computed is False
        assert classify_dsr_pvalue(1.0) is False

    def test_measured_dsr_pvalue_classified_computed(self):
        assert _validity_axis(dsr_pvalue=0.30).dsr_pvalue_computed is True
        assert classify_dsr_pvalue(0.30) is True

    def test_explicit_computed_flag_is_never_overwritten(self):
        """An explicit flag wins over sentinel derivation (adapter authority)."""
        axis = _validity_axis(dsr_pvalue=1.0, dsr_pvalue_computed=True)
        assert axis.dsr_pvalue_computed is True

    def test_validity_axis_defaults(self):
        axis = _validity_axis()
        assert axis.dsr_computed is None
        assert axis.pbo_absent_cause == "PBO_PRESENT"


# ── §8 M3 / spec:645: AST-walk guard (both directions) ──────────────────────

_GUARDED_ROOT = Path(unified_score.__file__).resolve().parent


def _is_overfit_references(root: Path) -> list[str]:
    """AST walk: every reference to the legacy predicate name under ``root``.

    Inspects Import/ImportFrom/Name/Attribute/Call nodes only — never raw
    text — so the token inside comments or docstrings cannot false-positive
    (spec:645 mandates AST, not grep alone; §9 ``test_no_is_overfit_import``).
    Returns ``"file:lineno kind"`` entries, empty when clean.
    """
    references: list[str] = []

    def _flag(path: Path, node: ast.AST, kind: str, name: str) -> None:
        references.append(f"{path}:{node.lineno} {kind} {name}")

    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "is_overfit" or alias.name.endswith(".is_overfit"):
                        _flag(path, node, "import", alias.name)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "is_overfit":
                        _flag(path, node, "import_from", alias.name)
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "is_overfit":
                    _flag(path, node, "call", func.id)
                elif isinstance(func, ast.Attribute) and func.attr == "is_overfit":
                    _flag(path, node, "call", func.attr)
            elif isinstance(node, ast.Name) and node.id == "is_overfit":
                _flag(path, node, "name", node.id)
            elif isinstance(node, ast.Attribute) and node.attr == "is_overfit":
                _flag(path, node, "attribute", node.attr)
    return references


class TestIsOverfitGuard:
    def test_no_is_overfit_import(self):
        """Green direction: the real ``scoring/`` tree has zero references to
        the legacy predicate name, and the walk demonstrably scanned the real
        modules (>= 2 files: __init__.py + unified_score.py)."""
        scanned = sorted(p.name for p in _GUARDED_ROOT.rglob("*.py"))
        assert len(scanned) >= 2
        assert "__init__.py" in scanned and "unified_score.py" in scanned
        assert _is_overfit_references(_GUARDED_ROOT) == []



class TestIsOverfitGuardProbe:
    def test_ast_walk_is_overfit_guard_fails_on_probe(self, tmp_path):
        scoring_dir = tmp_path / "scoring"
        scoring_dir.mkdir()
        probe = scoring_dir / "probe_is_overfit.py"
        probe.write_text(
            "from srf.pbo import is_overfit as legacy_check\n"
            "\n"
            "\n"
            "def probe(score):\n"
            "    if score.is_overfit:\n"
            "        return True\n"
            "    return is_overfit(0.5)\n",
            encoding="utf-8",
        )
        references = _is_overfit_references(scoring_dir)
        assert references, "probe module must flip the guard red"
        assert all(ref.startswith(str(probe)) for ref in references)
        kinds = {ref.split(" ", 1)[1].split(" ", 1)[0] for ref in references}
        assert "import_from" in kinds  # import shape
        assert "call" in kinds  # call shape
        assert "attribute" in kinds  # bare reference shape
        assert "name" in kinds  # bare-name argument to the call

    def test_guard_is_text_insensitive(self, tmp_path):
        """Mitigation pin: the token inside comments/docstrings must NOT trip
        the AST guard (only code nodes count)."""
        doc_dir = tmp_path / "scoring"
        doc_dir.mkdir()
        (doc_dir / "doc_only.py").write_text(
            '"""Mentions is_overfit in a docstring and # in a comment."""\n',
            encoding="utf-8",
        )
        assert _is_overfit_references(doc_dir) == []


# ── §4.1 import convention ──────────────────────────────────────────────────


class TestImportConvention:
    def test_unified_score_imports_standalone(self):
        """In a fresh interpreter with only ``src/forex_bot`` on ``sys.path``,
        importing the module pulls no tournament or backtest modules (§4.1)."""
        forex_bot_root = Path(unified_score.__file__).resolve().parents[1]
        code = (
            "import sys, json\n"
            f"sys.path.insert(0, {str(forex_bot_root)!r})\n"
            "import scoring.unified_score\n"
            "print(json.dumps(sorted(sys.modules)))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        modules = json.loads(proc.stdout.strip().splitlines()[-1])
        banned = [
            m for m in modules if m.split(".", 1)[0] in {"tournament", "backtest", "forex_bot"}
        ]
        assert banned == [], f"standalone import pulled banned modules: {banned}"
        assert "scoring.unified_score" in modules

    def test_package_reexports_public_surface(self):
        """Top-level package re-exports (spec §4.1 mirrors confidence/__init__)."""
        import scoring

        for name in (
            "SignalAxis",
            "MetaAxis",
            "ValidityAxis",
            "UnifiedCellScore",
            "pbo_tier",
            "block_rate",
            "classify_dsr_pvalue",
            "TierLabel",
            "ValiditySource",
            "NOT_APPLICABLE",
        ):
            assert hasattr(scoring, name)
