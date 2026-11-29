"""Feature-vocab bridge tests (G3-lite, card 64695902, memo §4 G-batch 3).

AC1: fixture brief → pinned feature dict/vector accepted by
``ConfidenceLearner.train`` (round-trip, synthetic trades).
AC2: vocab validated against the pinned ConfluenceResult mirror — kept
honest by a source-text citation of confluence.py (zero runtime import).
AC3: family dedupe enforced (duplicate-family briefs rejected within the
window; generator emit path enforces against recent + batch).
AC4: zero production wiring — AST import scan + runtime import-delta prove
no ``forex_bot.confidence`` contact; the only permitted reference is this
file's TYPE_CHECKING-only fixture import.
"""

from __future__ import annotations

import ast
import datetime as _dt
import json
import pathlib
import re
import sys
from typing import TYPE_CHECKING, Any

import pytest

from forex_bot.hopper.brief_schema import lint_brief
from forex_bot.hopper.edge_adapter import parse_edge_brief
from forex_bot.hopper.feature_vocab import (
    FAMILIES,
    FEATURE_VOCAB_KEY,
    FeatureVocabError,
    PINNED_CONFLUENCE_FIELDS,
    PINNED_VOCAB,
    dedupe_by_family,
    extract_feature_vocab,
    family_of,
    feature_dict,
    feature_vector,
    parse_iso_ts,
    validate_feature_vocab,
)
from forex_bot.hopper.generators.g3_confluence_lite import (
    ConfluenceCandidate,
    G3ConfluenceLite,
)
from forex_bot.ml.confidence_learner import ConfidenceLearner

if TYPE_CHECKING:  # AC4: type-check-only; never imported at runtime
    from forex_bot.confidence.confluence import ConfluenceResult

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

FIXTURE_VOCAB: dict[str, Any] = {
    "agreeing_strategies_count": 3,
    "agreeing_types": 2,
    "cross_type_agreement": True,
    "confluence_score": 0.7,
}

_FIXTURE_TEMPLATE = """# Confluence Hypothesis: dc-rsi fixture

**UUID:** 64695902-fixture-dc-rsi
**Source generator:** G3
**Generated at:** 2026-11-17T00:00:00+00:00
**Kill-date trigger:** trigger: date >= 2027-03-17
**Initial score:** 0.50

## HYPOTHESIS
XAUUSD M15 signals gain edge when the dc-rsi family agrees across archetypes.

Fixture body for the G3-lite bridge round-trip.

## MECHANISM
- Two archetype layers must agree before any order is placed.
- Cross-type agreement is the informational event; single-type is discounted.
- Confluence score enters the learner as pinned feature slugs.

## TIMEFRAME ARBITRAGE
M15 entry micro-structure vs H1 confirmation: the slower layer carries regime
information, the faster layer times execution.

## EVIDENCE OUTSIDE BACKTEST
- Wave-5/6 confluence families were mined and stage-tested manually.

## ALTERNATIVE EXPLANATIONS
- Same-family correlation is why family dedupe replaces the Pearson gate.
- Apparent confluence may be common-cause rather than independent confirmation.

## KILL CRITERIA
- Forward-test PF < 1.0 after 30 trades.
Kill trigger line: `trigger: date >= 2027-03-17 OR forward_test_trade_count < 20`

## RAW-MATERIAL PROVENANCE
- Fixture provenance: synthetic, card 64695902 test data only.

## PROPOSED TUNING / VARIANT
- rsi_period 14/21 x dc_lookback 20/26/32.

## SUGGESTED OWNER LANE
strategy

## INITIAL CONTAINMENT
Does NOT touch production; quarantined in the hopper until score >= 0.65 OR
explicit human gate. Calibration mode (Wave 1) forbids auto-promotion.

## FEATURE VOCAB
```json
{vocab_json}
```
"""

_FIXTURE_VOCAB_JSON = json.dumps({FEATURE_VOCAB_KEY: FIXTURE_VOCAB}, indent=2)
FIXTURE_BRIEF = _FIXTURE_TEMPLATE.format(vocab_json=_FIXTURE_VOCAB_JSON)

_NOW = _dt.datetime(2026, 11, 17, 3, 0, 0, tzinfo=_dt.timezone.utc)


def _synthetic_trades(names: list[str], n: int = 24) -> list[dict]:
    """Deterministic synthetic trades keyed to *names* (both outcome classes)."""
    values: dict[str, list[float]] = {
        "agreeing_strategies_count": [float(1 + i % 3) for i in range(n)],
        "agreeing_types": [float(1 + i % 2) for i in range(n)],
        "cross_type_agreement": [1.0 if i % 3 == 0 else 0.0 for i in range(n)],
        "confluence_score": [round(0.2 + 0.6 * (i % 6) / 5, 2) for i in range(n)],
    }
    return [
        {
            "features": [values[name][i] for name in names],
            "outcome": 1 if values["confluence_score"][i] >= 0.5 else 0,
        }
        for i in range(n)
    ]


def _dc_candidate(variant: str) -> ConfluenceCandidate:
    return ConfluenceCandidate(
        family="dc-rsi",
        variant=variant,
        symbol="XAUUSD",
        timeframe="M15",
        confirming_tfs="H1 dual-DC trend",
        entry_logic=(
            "RSI reversion with Donchian-mid exit, admitted only while the H1 "
            "DC slope agrees with the entry direction."
        ),
        tuned_axis="rsi_period 14/21 x dc_lookback 20/26/32.",
        evidence=(
            "Wave-5 dc-rsi grids (data/bqes2/2026-11-02-wave5-confluence) "
            "cleared factory cost/spread gates on M15."
        ),
        feature_vocab=dict(FIXTURE_VOCAB),
    )


def _candidates() -> list[ConfluenceCandidate]:
    dc = _dc_candidate("m15-dc20")
    kz = ConfluenceCandidate(
        family="kz-adx",
        variant="m5-adx23",
        symbol="XAUUSD",
        timeframe="M5",
        confirming_tfs="M15 killzone session gate",
        entry_logic=(
            "Killzone-bound N-bar range breakout AND-gated with ADX-14 >= 23."
        ),
        tuned_axis="adx_threshold 20/23/26, breakout_lookback fixed 8.",
        evidence=(
            "Wave-5 kz-adx grids cleared factory gates on M5 endpoints "
            "(killzone-mom wave-2/3 precedent)."
        ),
        feature_vocab={
            "agreeing_strategies_count": 2,
            "agreeing_types": 2,
            "cross_type_agreement": True,
            "confluence_score": 0.5,
        },
    )
    sq = ConfluenceCandidate(
        family="sq-vol",
        variant="m15-mfl55",
        symbol="XAUUSD",
        timeframe="M15",
        confirming_tfs="H1 volatility regime",
        entry_logic="Squeeze release breakout gated by H1 volatility floor 55.",
        tuned_axis="mfl 50/55/60, atr clamp 10-30 pips.",
        evidence="Wave-5 sq-vol grids stage-tested; squeeze literature precedent.",
        feature_vocab={
            "agreeing_strategies_count": 2,
            "agreeing_types": 1,
            "cross_type_agreement": False,
            "confluence_score": 0.3,
        },
    )
    return [dc, kz, sq]


# --- AC1: fixture brief -> learner train path (round-trip) -------------------


def test_fixture_brief_passes_strict_lint_and_adapter_parse():
    lint_brief(FIXTURE_BRIEF, name="dc-rsi-confluence-lite-m15-dc20.md")
    brief = parse_edge_brief(FIXTURE_BRIEF, name="dc-rsi-confluence-lite-m15-dc20.md")
    # adapter derives brief_id via brief_slug(): .md stripped by design
    assert brief.name == "dc-rsi-confluence-lite-m15-dc20"
    assert brief.kill_trigger.startswith("trigger:")


def test_fixture_brief_feature_dict_is_pinned_ordered():
    vocab = extract_feature_vocab(FIXTURE_BRIEF)
    validate_feature_vocab(vocab)
    fd = feature_dict(vocab)
    assert list(fd) == list(PINNED_VOCAB)
    assert fd == {
        "agreeing_strategies_count": 3.0,
        "agreeing_types": 2.0,
        "cross_type_agreement": 1.0,
        "confluence_score": 0.7,
    }


def test_fixture_brief_round_trip_into_learner_train():
    brief = parse_edge_brief(FIXTURE_BRIEF, name="dc-rsi-confluence-lite-m15-dc20.md")
    names, values = feature_vector(extract_feature_vocab(brief.body))
    assert names == list(PINNED_VOCAB)
    learner = ConfidenceLearner("XAUUSD", "M15")
    weights = learner.train(_synthetic_trades(names), names)
    assert learner.is_trained is True
    assert learner.feature_names == names  # the vocabulary join
    assert set(weights) == set(names)
    assert all(0.0 <= w <= 1.0 for w in weights.values())
    proba = learner.predict_proba(values)
    assert 0.0 <= proba <= 1.0


def test_emitted_briefs_parse_lint_and_round_trip_into_learner():
    out = G3ConfluenceLite().emit_briefs(_candidates(), provenance="card 64695902", now=_NOW)
    assert [name for name, _ in out] == [
        "dc-rsi-confluence-lite-m15-dc20.md",
        "kz-adx-confluence-lite-m5-adx23.md",
        "sq-vol-confluence-lite-m15-mfl55.md",
    ]
    for name, text in out:
        lint_brief(text, name=name)  # strict §5.1 lint
        brief = parse_edge_brief(text, name=name)  # G1a adapter reuse
        vocab = extract_feature_vocab(brief.body)
        validate_feature_vocab(vocab)
        assert set(vocab) == set(PINNED_VOCAB)
    names, values = feature_vector(extract_feature_vocab(out[0][1]))
    learner = ConfidenceLearner("XAUUSD", "M15")
    weights = learner.train(_synthetic_trades(names), names)
    assert learner.feature_names == names
    assert set(weights) == set(names)
    assert 0.0 <= learner.predict_proba(values) <= 1.0


# --- AC2: pinned vocabulary validation + confluence.py mirror ----------------


def test_vocab_validation_rejects_unknown_missing_and_untyped():
    with pytest.raises(FeatureVocabError) as excinfo:
        validate_feature_vocab({**FIXTURE_VOCAB, "pearson_r": 0.42})
    assert "unknown slugs" in str(excinfo.value)

    incomplete = {k: v for k, v in FIXTURE_VOCAB.items() if k != "confluence_score"}
    with pytest.raises(FeatureVocabError) as excinfo:
        validate_feature_vocab(incomplete)
    assert "missing pinned slugs" in str(excinfo.value)

    bad_types = {
        **FIXTURE_VOCAB,
        "agreeing_types": "2",
        "cross_type_agreement": 1,
        "confluence_score": 1.5,
    }
    with pytest.raises(FeatureVocabError) as excinfo:
        validate_feature_vocab(bad_types)
    message = str(excinfo.value)
    assert "agreeing_types" in message
    assert "cross_type_agreement" in message
    assert "confluence_score" in message


def test_extract_requires_feature_vocab_block_and_json_object():
    body_only = FIXTURE_BRIEF.split("## FEATURE VOCAB")[0].rstrip() + "\n"
    with pytest.raises(FeatureVocabError):
        extract_feature_vocab(body_only)
    unparsable = FIXTURE_BRIEF.replace(_FIXTURE_VOCAB_JSON, "{not json")
    with pytest.raises(FeatureVocabError):
        extract_feature_vocab(unparsable)
    non_object = FIXTURE_BRIEF.replace(_FIXTURE_VOCAB_JSON, json.dumps([1, 2, 3]))
    with pytest.raises(FeatureVocabError):
        extract_feature_vocab(non_object)


def test_pinned_mirror_matches_confluence_source():
    """AC2 pin: the mirror still matches the live confluence.py dataclass.

    Source-text citation, deliberately not an import (AC4): parse the
    ``ConfluenceResult`` field lines and assert the pinned mirror lists
    exactly those fields with the expected types. If confluence.py drifts,
    this fails and the pin must be consciously re-mirrored.
    """
    source = (REPO_ROOT / "src" / "forex_bot" / "confidence" / "confluence.py").read_text(
        encoding="utf-8"
    )
    class_body = source.split("class ConfluenceResult", 1)[1].split("\nclass ", 1)[0]
    live_fields = dict(
        re.findall(r"^\s{4}(\w+):\s*([^=\n]+?)\s*=", class_body, re.MULTILINE)
    )
    mirrored = dict(PINNED_CONFLUENCE_FIELDS)
    assert set(live_fields) == set(mirrored), (
        f"ConfluenceResult drifted vs the pin: live={sorted(live_fields)} "
        f"pin={sorted(mirrored)}"
    )
    assert live_fields["cross_type_agreement"].startswith("bool")
    assert live_fields["confluence_score"].startswith("float")
    for field_name in ("agreeing_strategies", "agreeing_types", "agreeing_timeframes"):
        assert live_fields[field_name].startswith("list[")
    assert mirrored["agreeing_strategies"] == "agreeing_strategies_count"
    assert mirrored["agreeing_types"] == "agreeing_types"
    assert mirrored["agreeing_timeframes"] is None
    assert mirrored["cross_type_agreement"] == "cross_type_agreement"
    assert mirrored["confluence_score"] == "confluence_score"
    assert set(PINNED_VOCAB) == {s for s in mirrored.values() if s is not None}


# --- AC3: family dedupe -------------------------------------------------------


def test_family_of_pinned_and_generic():
    assert set(FAMILIES) == {"dc-rsi", "kz-adx", "sq-vol"}
    assert family_of("dc-rsi-m15-dc20.md") == "dc-rsi"
    assert family_of("dc-rsi-m15-dc20-hypothesis.md") == "dc-rsi"
    assert family_of("kz_adx_confluence-hypothesis.md") == "kz-adx"
    assert family_of("sq-vol-confluence-lite-m15-mfl55.md") == "sq-vol"
    assert family_of("squeeze-vol-m15-x.md") == "squeeze-vol"  # generic fallback


def test_parse_iso_ts_normalizes_and_fails_soft():
    aware = parse_iso_ts("2026-11-15T00:00:00+00:00")
    assert aware is not None and aware.tzinfo is not None
    assert parse_iso_ts("2026-11-15T00:00:00Z") == aware  # Z suffix normalized
    naive = parse_iso_ts("2026-11-15 00:00:00")
    assert naive is not None and naive.tzinfo is not None  # naive assumed UTC
    assert parse_iso_ts("not-a-date") is None


def test_dedupe_rejects_second_same_family_within_window():
    window = _dt.timedelta(days=7)
    entries = [
        ("dc-rsi-confluence-lite-m15-dc20.md", "2026-11-10T00:00:00+00:00"),
        ("dc-rsi-confluence-lite-m15-dc26.md", "2026-11-13T00:00:00+00:00"),
        ("kz-adx-confluence-lite-m5-adx23.md", "2026-11-13T00:00:00+00:00"),
        ("dc-rsi-confluence-lite-m5-dc32.md", "2026-11-18T00:00:00+00:00"),
        ("dc-rsi-confluence-lite-h1-dc20.md", "2026-11-20T00:00:00+00:00"),
    ]
    decisions = {d.name: d for d in dedupe_by_family(entries, window=window)}
    assert decisions["dc-rsi-confluence-lite-m15-dc20.md"].kept
    rejected = decisions["dc-rsi-confluence-lite-m15-dc26.md"]
    assert not rejected.kept
    assert rejected.reason == "duplicate-family"
    assert rejected.family == "dc-rsi"
    assert decisions["kz-adx-confluence-lite-m5-adx23.md"].kept
    assert decisions["dc-rsi-confluence-lite-m5-dc32.md"].kept  # window elapsed
    assert not decisions["dc-rsi-confluence-lite-h1-dc20.md"].kept  # re-anchored


def test_emit_skips_duplicate_family_against_recent_and_batch():
    gen = G3ConfluenceLite()
    out = gen.emit_briefs(
        _candidates(),
        provenance="card 64695902",
        now=_NOW,
        recent=[("dc-rsi-confluence-lite-m15-dc20.md", "2026-11-15T00:00:00+00:00")],
    )
    names = [name for name, _ in out]
    assert "dc-rsi-confluence-lite-m15-dc20.md" not in names  # +2d within window
    assert "kz-adx-confluence-lite-m5-adx23.md" in names
    assert "sq-vol-confluence-lite-m15-mfl55.md" in names

    out_batch = gen.emit_briefs(
        [_dc_candidate("m15-dc20"), _dc_candidate("m15-dc26")],
        provenance="card 64695902",
        now=_NOW,
    )
    assert len(out_batch) == 1  # one brief per family per batch
    assert out_batch[0][0] == "dc-rsi-confluence-lite-m15-dc20.md"  # name tiebreak

    out_known = gen.emit_briefs(
        _candidates(),
        provenance="card 64695902",
        now=_NOW,
        known_slugs={"dc-rsi-confluence-lite-m15-dc20.md"},
    )
    assert "dc-rsi-confluence-lite-m15-dc20.md" not in [n for n, _ in out_known]


def test_emit_fails_loud_on_vocab_outside_pin():
    bad = _dc_candidate("m15-dc20")
    bad.feature_vocab = {**bad.feature_vocab, "pearson_r": 0.5}
    with pytest.raises(FeatureVocabError):
        G3ConfluenceLite().emit_briefs([bad], provenance="card 64695902", now=_NOW)


# --- AC4: zero production wiring ---------------------------------------------


def _confidence_import_lines(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            ("forex_bot.confidence", "confidence")
        ):
            lines.append(node.lineno)
    return lines


def test_src_modules_have_no_confidence_imports():
    """AC4: neither bridge module references forex_bot.confidence at all."""
    sources = [
        REPO_ROOT / "src" / "forex_bot" / "hopper" / "feature_vocab.py",
        REPO_ROOT / "src" / "forex_bot" / "hopper" / "generators" / "g3_confluence_lite.py",
    ]
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert not _confidence_import_lines(tree), f"{path} imports confidence/"


def test_this_fixture_confidence_reference_is_type_check_only():
    """The card's only permitted confidence import stays under TYPE_CHECKING."""
    tree = ast.parse(pathlib.Path(__file__).read_text(encoding="utf-8"))
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            for stmt in node.body:
                guarded.update(range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1))
    lines = _confidence_import_lines(tree)
    assert lines, "fixture must carry exactly the TYPE_CHECKING-only import"
    assert all(line in guarded for line in lines)


def test_importing_bridge_does_not_load_confidence_modules():
    before = {m for m in sys.modules if m.startswith("forex_bot.confidence")}
    assert not before, f"precondition: confidence already loaded: {before}"
    import forex_bot.hopper.feature_vocab  # noqa: F401
    import forex_bot.hopper.generators.g3_confluence_lite  # noqa: F401

    loaded = {
        m for m in sys.modules if m.startswith("forex_bot.confidence")
    }
    assert not loaded, f"bridge pulled in confidence modules: {loaded}"
