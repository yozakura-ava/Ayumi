"""Edge-format adapter tests (G-batch 1a, card 1598cd8b).

AC1: every ``docs/edges/*-hypothesis.md`` present parses via the adapter
with zero schema errors (14 tracked floor; 19 with the wave-1 intake files
present in the checkout — they are untracked intake data, card dc18cb6e).
"""

import pathlib

import pytest

from forex_bot.hopper.brief_schema import BriefLintError
from forex_bot.hopper.edge_adapter import (
    EdgeParseError,
    brief_slug,
    load_sidecar_rows,
    match_sidecar,
    parse_edge_brief,
    parse_edge_brief_file,
)
from forex_bot.hopper.log import HopperLog

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
EDGES_DIR = REPO_ROOT / "docs" / "edges"

EDGE_BRIEF = """# Edge Hypothesis: Adapter Fixture

## HYPOTHESIS
A proxy hypothesis body used by the adapter tests.

## MECHANISM
1. **Step one.** Causal step text for the fixture.
2. **Step two.** Additional causal text.

## KILL CRITERIA
Kill trigger line: `trigger: date >= 2027-01-31 OR record_count < 100`

1. PF < 1.0 after 30 trades.
2. Sharpe < 0.3 after 750 sessions.

## SCORE STUB
```json
{"brief": "adapter-fixture", "generated_at": "2026-11-16T15:20:00+00:00", "initial_score": 0.42}
```
"""

EDGE_BRIEF_NO_STUB = EDGE_BRIEF.split("## SCORE STUB")[0].rstrip() + "\n"

SIDECAR_ROW = {
    "ts": "2026-11-16T15:30:00+00:00",
    "event": "brief_created",
    "lifecycle": "ACTIVE",
    "brief_id": "adapter-fixture",
    "brief_path": "docs/edges/adapter-fixture-hypothesis.md",
    "lane": "outside-method-intake-wave1",
    "card": "dc18cb6e-623c-4f56-8411-1732f5be382c",
    "author": "satsuki",
    "initial_score": 0.44,
    "gate": 0.65,
    "auto_promote": False,
    "kill_trigger": "trigger: research.duckdb.x.record_count < 10 OR date >= 2027-02-28",
}

# §5.1-format generator-emitted brief (exercises the opt-in lint path).
SECTION_51_BRIEF = """# Hopper Brief: lint-fixture

**UUID:** 11111111-2222-3333-4444-555555555555
**Source generator:** G2
**Generated at:** 2026-11-01T18:00:00+00:00
**Kill-date trigger:** trigger: date >= 2027-03-01
**Initial score:** 0.50

## HYPOTHESIS
A mean-reversion edge exists in choppy regimes.

## MECHANISM
- Choppy price mean-reverts around anchors.
- Trend gates are inactive in choppy regimes.
- Regime-filtered entries capture the reversal.
- Session bounds cap tail risk.

## TIMEFRAME ARBITRAGE
H1 regime classification informs M15 entries.

## EVIDENCE OUTSIDE BACKTEST
- Short-horizon reversal conditional on volatility (2018).
- Internal regime validation reports.

## ALTERNATIVE EXPLANATIONS
- Small sample of choppy windows.

## KILL CRITERIA
- Forward-test PF < 1.0 after 30 trades.
- Rolling 60d Sharpe < 0.5 for 2 months.
- Drawdown > 6% in 30d.

## RAW-MATERIAL PROVENANCE
- G2 scan of regime PF table.

## PROPOSED TUNING / VARIANT
- Add hard regime gate.

## SUGGESTED OWNER LANE
strategy

## INITIAL CONTAINMENT
Does NOT touch production; quarantined until human gate.
"""


def test_all_present_edge_briefs_parse_zero_errors():
    paths = sorted(EDGES_DIR.glob("*-hypothesis.md"))
    assert len(paths) >= 14, f"expected the 14 tracked briefs, found {len(paths)}"
    for path in paths:
        brief = parse_edge_brief_file(path, sidecar_rows={})
        assert brief.name, path
        assert brief.uuid, path
        assert brief.body == path.read_text(encoding="utf-8"), path


def test_sidecar_overlay_fills_fields():
    brief = parse_edge_brief(
        EDGE_BRIEF, name="adapter-fixture-hypothesis.md", sidecar=SIDECAR_ROW
    )
    assert brief.name == "adapter-fixture"
    assert brief.uuid == "adapter-fixture"
    assert brief.initial_score == 0.44  # sidecar wins over the markdown stub
    assert brief.lane == "outside-method-intake-wave1"
    assert brief.author == "satsuki"
    assert brief.kill_trigger == SIDECAR_ROW["kill_trigger"]  # sidecar wins
    assert brief.brief_path == "docs/edges/adapter-fixture-hypothesis.md"
    assert brief.sidecar == SIDECAR_ROW


def test_sidecar_uuid_preferred_when_present():
    row = {**SIDECAR_ROW, "uuid": "11111111-2222-3333-4444-555555555555"}
    brief = parse_edge_brief(
        EDGE_BRIEF, name="adapter-fixture-hypothesis.md", sidecar=row
    )
    assert brief.uuid == "11111111-2222-3333-4444-555555555555"
    assert brief.name == "adapter-fixture"


def test_markdown_fallbacks_without_sidecar():
    brief = parse_edge_brief(EDGE_BRIEF, name="adapter-fixture-hypothesis.md")
    assert brief.name == "adapter-fixture"  # SCORE STUB brief id
    assert brief.initial_score == 0.42  # stub score
    assert brief.generated_at == "2026-11-16T15:20:00+00:00"  # stub timestamp
    assert brief.kill_trigger.startswith("trigger:")  # extracted from markdown
    assert brief.author == ""
    assert brief.lane == ""


def test_generated_at_sidecar_ts_fallback():
    brief = parse_edge_brief(
        EDGE_BRIEF_NO_STUB, name="adapter-fixture-hypothesis.md", sidecar=SIDECAR_ROW
    )
    assert brief.generated_at == SIDECAR_ROW["ts"]
    bare = parse_edge_brief(EDGE_BRIEF_NO_STUB, name="adapter-fixture-hypothesis.md")
    assert bare.generated_at == ""


def test_match_sidecar_path_forms():
    rows = {"docs/edges/adapter-fixture-hypothesis.md": SIDECAR_ROW}
    assert match_sidecar(rows, "docs/edges/adapter-fixture-hypothesis.md") is SIDECAR_ROW
    assert match_sidecar(rows, EDGES_DIR / "adapter-fixture-hypothesis.md") is SIDECAR_ROW
    assert match_sidecar(rows, "adapter-fixture-hypothesis.md") is SIDECAR_ROW
    assert match_sidecar(rows, "docs/edges/other-hypothesis.md") is None
    assert match_sidecar(None, "docs/edges/adapter-fixture-hypothesis.md") is None


def test_opt_in_lint_flag():
    # Default: lenient Edge parse succeeds where the §5.1 lint rejects.
    brief = parse_edge_brief(EDGE_BRIEF, name="adapter-fixture-hypothesis.md")
    assert brief.sections
    with pytest.raises(BriefLintError):
        parse_edge_brief(EDGE_BRIEF, name="adapter-fixture-hypothesis.md", lint=True)
    # Opt-in lint parses a generator-emitted §5.1 brief end-to-end.
    linted = parse_edge_brief(SECTION_51_BRIEF, name="lint-fixture.md", lint=True)
    assert linted.source_generator == "G2"


def test_exactly_one_row_per_parse_action(tmp_path):
    brief_file = tmp_path / "adapter-fixture-hypothesis.md"
    brief_file.write_text(EDGE_BRIEF, encoding="utf-8")
    log_path = tmp_path / "hopper_log.jsonl"
    log = HopperLog(log_path)

    parse_edge_brief_file(brief_file, sidecar_rows={}, log=log)
    rows = log.rows()
    assert len(rows) == 1
    assert rows[0]["event"] == "brief_parsed"
    assert rows[0]["brief_id"] == "adapter-fixture"
    assert rows[0]["source"] == "edge_adapter"

    parse_edge_brief_file(brief_file, sidecar_rows={}, log=log)
    rows = log.rows()
    assert len(rows) == 2  # one row per action, no duplicates
    assert all(r["event"] == "brief_parsed" for r in rows)


def test_no_log_means_no_side_effects(tmp_path):
    brief_file = tmp_path / "adapter-fixture-hypothesis.md"
    brief_file.write_text(EDGE_BRIEF, encoding="utf-8")
    parse_edge_brief_file(brief_file, sidecar_rows={}, log=None)
    assert not (tmp_path / "hopper_log.jsonl").exists()
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "prose only, no heading\n",
        "## ORPHAN SECTION\nno top heading\n",
    ],
)
def test_structurally_broken_input_raises(text):
    with pytest.raises(EdgeParseError):
        parse_edge_brief(text, name="broken.md")


def test_brief_slug():
    assert brief_slug("docs/edges/foo-hypothesis.md") == "foo"
    assert brief_slug("bar-hypothesis.md") == "bar"
    assert brief_slug("plain.md") == "plain"


def test_load_sidecar_rows_reads_pinned_log(tmp_path):
    log_path = tmp_path / "hopper_log.jsonl"
    log = HopperLog(log_path)
    log.append("brief_created", {"brief_path": "docs/edges/a-hypothesis.md", "brief_id": "a"})
    log.append("scored", {"brief_path": "docs/edges/a-hypothesis.md"})
    log.append("brief_created", {"brief_path": "docs/edges/b-hypothesis.md", "brief_id": "b"})
    index = load_sidecar_rows(log_path)
    assert set(index) == {"docs/edges/a-hypothesis.md", "docs/edges/b-hypothesis.md"}
    assert index["docs/edges/a-hypothesis.md"]["brief_id"] == "a"
