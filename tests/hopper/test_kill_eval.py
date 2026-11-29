"""Tests for hopper kill_eval (G1b — card e5b835e2-34d5-4233-a9d6-0affe8638329).

Pins:
- the 0.65 gate boundary: 0.649 = kill / 0.650 = keep / 0.651 = keep (no off-by-one);
- the §5.3 trigger grammar: every design example × 4 pinned fixture contexts = 20/20
  deterministic verdicts (same input + pinned clock ⇒ same verdict);
- the lint-error contract: malformed triggers raise lint-style errors, never crash;
- the kill write path: one ``brief_killed`` log row, ``docs/edges`` untouched;
- the real sidecar trigger shapes from ``data/research/hopper_log.jsonl`` (wave-1).
"""

from __future__ import annotations

import datetime as dt
import json
import os

import pytest

from forex_bot.hopper import kill_eval
from forex_bot.hopper.brief_schema import BriefLintError
from forex_bot.hopper.kill_eval import (
    EvalContext,
    KillTriggerLintError,
    evaluate_brief,
    evaluate_trigger,
    gate_decision,
    parse_trigger,
)
from forex_bot.hopper.log import HopperLog
from forex_bot.hopper.scorer import AUTO_PROMOTE_THRESHOLD

AS_OF = dt.date(2026, 11, 17)


# ─────────────────────────── gate boundary (AC2) ───────────────────────────


def test_gate_constant_is_shipped_threshold():
    assert kill_eval.GATE == 0.65
    assert AUTO_PROMOTE_THRESHOLD == 0.65  # single source of truth


@pytest.mark.parametrize(
    ("score", "verdict", "margin"),
    [
        (0.649, "kill", -0.001),
        (0.650, "keep", 0.0),
        (0.651, "keep", 0.001),
    ],
)
def test_gate_boundary_pinned(score: float, verdict: str, margin: float) -> None:
    decision = gate_decision(score)
    assert decision.verdict == verdict
    assert decision.margin == margin


def test_gate_unscored_is_not_silently_killed() -> None:
    decision = gate_decision(None)
    assert decision.verdict == "unscored"
    assert decision.margin is None
    assert decision.band is None


def test_cli_score_boundary_keep_at_gate(capsys: pytest.CaptureFixture[str]) -> None:
    rc = kill_eval.main(
        ["score", "--brief", "b.md", "--score", "0.650",
         "--trigger", "date >= 2027-01-01", "--as-of", "2026-11-17"]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "VERDICT keep" in out
    assert "margin=+0.000" in out


# ──────────────── §5.3 grammar examples × pinned fixtures (20/20) ────────────────

EXAMPLES: dict[str, str] = {
    "E1": "trigger: date >= 2027-01-01",
    "E2": "trigger: forward_test_trade_count >= 50",
    "E3": "trigger: research.duckdb.qa_failures.jsonl record_count >= 1000",
    "E4": "trigger: regime_distribution.trending >= 0.60 OR date >= 2025-12-31",
    "E5": "trigger: hopper_score_below(0.40, count=2) OR date >= 2026-12-31",
}

CONTEXTS: dict[str, dict] = {
    "baseline_early": {
        "today": "2026-06-01",
        "metrics": {
            "forward_test_trade_count": 12,
            "research.duckdb.qa_failures.jsonl": 0,
            "regime_distribution.trending": 0.31,
        },
        "scores": [0.52, 0.55],
    },
    "dates_past": {
        "today": "2027-02-01",
        "metrics": {
            "forward_test_trade_count": 12,
            "research.duckdb.qa_failures.jsonl": 0,
            "regime_distribution.trending": 0.31,
        },
        "scores": [0.52, 0.55],
    },
    "counts_hit": {
        "today": "2026-06-01",
        "metrics": {
            "forward_test_trade_count": 50,
            "research.duckdb.qa_failures.jsonl": 1000,
            "regime_distribution.trending": 0.59,
        },
        "scores": [0.39, 0.35],
    },
    "regime_hit_boundary": {
        "today": "2026-06-01",
        "metrics": {
            "forward_test_trade_count": 12,
            "research.duckdb.qa_failures.jsonl": 0,
            "regime_distribution.trending": 0.60,
        },
        "scores": [0.45],
    },
}

# pinned fired-predicate sets, keyed (example, context); empty set = trigger not fired
EXPECTED: dict[tuple[str, str], set[str]] = {
    ("E1", "baseline_early"): set(),
    ("E2", "baseline_early"): set(),
    ("E3", "baseline_early"): set(),
    ("E4", "baseline_early"): {"date >= 2025-12-31"},  # clock 2026-06-01 already past that date
    ("E5", "baseline_early"): set(),
    ("E1", "dates_past"): {"date >= 2027-01-01"},
    ("E2", "dates_past"): set(),
    ("E3", "dates_past"): set(),
    ("E4", "dates_past"): {"date >= 2025-12-31"},
    ("E5", "dates_past"): {"date >= 2026-12-31"},
    ("E1", "counts_hit"): set(),
    ("E2", "counts_hit"): {"forward_test_trade_count >= 50"},
    ("E3", "counts_hit"): {"research.duckdb.qa_failures.jsonl record_count >= 1000"},
    ("E4", "counts_hit"): {"date >= 2025-12-31"},  # regime 0.59 < 0.60, but clock past the date
    ("E5", "counts_hit"): {"hopper_score_below(0.40, count=2)"},
    ("E1", "regime_hit_boundary"): set(),
    ("E2", "regime_hit_boundary"): set(),
    ("E3", "regime_hit_boundary"): set(),
    ("E4", "regime_hit_boundary"): {
        "regime_distribution.trending >= 0.60",  # >= inclusive at the boundary
        "date >= 2025-12-31",
    },
    ("E5", "regime_hit_boundary"): set(),
}


def test_grammar_examples_20_20_deterministic() -> None:
    checked = 0
    for example_id, trigger in EXAMPLES.items():
        predicates = parse_trigger(trigger)
        assert len(predicates) == trigger.count(" OR ") + 1
        for context_id, data in CONTEXTS.items():
            ctx = kill_eval.context_from_mapping(data)
            first = evaluate_trigger(trigger, ctx)
            second = evaluate_trigger(trigger, kill_eval.context_from_mapping(data))
            expected = EXPECTED[(example_id, context_id)]
            assert first.fired == bool(expected), (example_id, context_id, first)
            assert set(first.fired_names) == expected, (example_id, context_id, first)
            # byte-identical determinism: fresh context build, same pinned clock
            assert second.fired_names == first.fired_names
            assert [(p.status, p.detail) for p in first.predicates] == [
                (p.status, p.detail) for p in second.predicates
            ]
            checked += 1
    assert checked == 20


# ──────────────── live sidecar trigger shapes (wave-1 corpus) ────────────────

TSMOM_TRIGGER = (
    "research.duckdb.tsmom_daily_is.record_count < 750 sessions "
    "OR date >= 2027-06-30 "
    "OR regime_distribution.choppy_daily >= 0.60 for 60 consecutive sessions"
)
FAMILY_TRIGGER = (
    "research.duckdb.family_trades.record_count < 300 per pair "
    "OR date >= 2027-02-28 "
    "OR spread_regime.source_md5 != audited_md5"
)


def test_sidecar_record_count_kill_fires_when_data_dies() -> None:
    ctx = EvalContext(
        today=AS_OF, metrics={"research.duckdb.tsmom_daily_is.record_count": 700}
    )
    result = evaluate_trigger(TSMOM_TRIGGER, ctx)
    assert result.fired is True
    assert result.fired_names == [
        "research.duckdb.tsmom_daily_is.record_count < 750 sessions"
    ]


def test_sidecar_trigger_not_fired_healthy_metrics() -> None:
    ctx = EvalContext(
        today=AS_OF, metrics={"research.duckdb.tsmom_daily_is.record_count": 800}
    )
    result = evaluate_trigger(TSMOM_TRIGGER, ctx)
    assert result.fired is False
    assert len(result.unresolvable) == 1  # 60-session regime series absent


def test_sidecar_series_persistence_window() -> None:
    healthy = {"research.duckdb.tsmom_daily_is.record_count": 800}
    held = EvalContext(
        today=AS_OF, metrics=healthy,
        series={"regime_distribution.choppy_daily": [0.60] * 60},
    )
    result = evaluate_trigger(TSMOM_TRIGGER, held)
    assert result.fired is True

    broken_streak = EvalContext(
        today=AS_OF, metrics=healthy,
        series={"regime_distribution.choppy_daily": [0.20] + [0.60] * 59},
    )
    result = evaluate_trigger(TSMOM_TRIGGER, broken_streak)
    assert result.fired is False
    assert result.predicates[-1].status == "not_fired"

    short = EvalContext(
        today=AS_OF, metrics=healthy,
        series={"regime_distribution.choppy_daily": [0.60] * 59},
    )
    result = evaluate_trigger(TSMOM_TRIGGER, short)
    assert result.fired is False
    assert result.predicates[-1].status == "unresolvable"


def test_sidecar_label_inequality_fires() -> None:
    ctx = EvalContext(
        today=AS_OF,
        metrics={"research.duckdb.family_trades.record_count": 350},
        labels={"spread_regime.source_md5": "aaa", "audited_md5": "bbb"},
    )
    result = evaluate_trigger(FAMILY_TRIGGER, ctx)
    assert result.fired is True
    assert result.fired_names == ["spread_regime.source_md5 != audited_md5"]


def test_sidecar_label_equality_not_fired() -> None:
    ctx = EvalContext(
        today=AS_OF,
        metrics={"research.duckdb.family_trades.record_count": 350},
        labels={"spread_regime.source_md5": "same", "audited_md5": "same"},
    )
    result = evaluate_trigger(FAMILY_TRIGGER, ctx)
    assert result.fired is False
    assert result.unresolvable == []


VOL_IMB_TRIGGER = (
    "research.duckdb.vol_imb_proxy_is.record_count < 200 trades per pair "
    "OR date >= 2027-01-31 "
    "OR volume_feed.source_md5 != baseline_md5"
)


def test_sidecar_unit_annotation_any_order() -> None:
    """'trades per pair' (units before per-pair) parses like 'per pair' does."""
    dead = EvalContext(today=AS_OF, metrics={"research.duckdb.vol_imb_proxy_is.record_count": 150})
    result = evaluate_trigger(VOL_IMB_TRIGGER, dead)
    assert result.fired is True
    assert result.fired_names == [
        "research.duckdb.vol_imb_proxy_is.record_count < 200 trades per pair"
    ]
    healthy = EvalContext(today=AS_OF, metrics={"research.duckdb.vol_imb_proxy_is.record_count": 300})
    result = evaluate_trigger(VOL_IMB_TRIGGER, healthy)
    assert result.fired is False
    # the != label predicate has no labels in this context: unresolvable, never fires
    assert len(result.unresolvable) == 1


# ──────────────────── combined decision precedence ────────────────────


def test_fired_trigger_kills_even_above_gate() -> None:
    ctx = EvalContext(today=dt.date(2027, 2, 1))
    decision = evaluate_brief(score=0.90, trigger="trigger: date >= 2027-01-01", ctx=ctx)
    assert decision.verdict == "kill"
    assert decision.trigger_fired is True
    assert decision.fired == ["date >= 2027-01-01"]
    assert decision.margin == 0.25  # gate margin still reported


def test_gate_keep_when_trigger_not_fired() -> None:
    ctx = EvalContext(today=dt.date(2026, 1, 1))
    decision = evaluate_brief(score=0.70, trigger="trigger: date >= 2027-01-01", ctx=ctx)
    assert decision.verdict == "keep"


def test_unresolvable_predicate_never_fires() -> None:
    ctx = EvalContext(today=AS_OF)  # no metrics at all
    decision = evaluate_brief(score=0.70, trigger=TSMOM_TRIGGER, ctx=ctx)
    assert decision.verdict == "keep"
    assert decision.trigger_fired is False
    assert len(decision.unresolvable) >= 1


def test_trigger_without_context_is_rejected() -> None:
    with pytest.raises(ValueError):
        evaluate_brief(score=0.70, trigger="trigger: date >= 2027-01-01", ctx=None)


# ──────────────────── malformed triggers: lint, not crash (AC4) ────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        "trigger: kill it when things look bad",  # prose passes residue lint, no comparison
        "trigger: date >= tomorrow",  # date predicate needs a date literal
        "trigger: hopper_score_below(0.40",  # unbalanced call
        "trigger: a >= 1 AND b < 2",  # AND unsupported (OR-combined grammar)
        "trigger: ",  # empty expression
        "no explicit trigger line",  # unparseable fragment
        "trigger: date >=",  # missing literal
        "trigger: regime_distribution.trending > high",  # ordering on identifier
        "trigger: date >= 2027-01-01 OR",  # dangling OR
    ],
)
def test_malformed_trigger_raises_lint_style(bad: str) -> None:
    with pytest.raises(BriefLintError) as excinfo:
        evaluate_trigger(bad, EvalContext(today=AS_OF))
    assert excinfo.value.errors  # lint-style message list, not a crash


def test_killtrigger_lint_error_subclasses_brief_lint_error() -> None:
    assert issubclass(KillTriggerLintError, BriefLintError)


@pytest.mark.parametrize(
    "bad",
    [
        "trigger: kill it when things look bad",
        "trigger: a >= 1 AND b < 2",
    ],
)
def test_cli_lint_error_no_traceback(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    rc = kill_eval.main(["eval", "--trigger", bad, "--as-of", "2026-11-17"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "LINT ERROR" in captured.err
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out


# ──────────────── kill write path: log event + state flag ONLY (memo AC3) ────────────────


def test_kill_logs_one_row_and_moves_nothing(tmp_path) -> None:
    briefs = tmp_path / "edges"
    briefs.mkdir()
    brief = briefs / "x-hypothesis.md"
    brief.write_text("# Edge Hypothesis: X\n\nBody.\n", encoding="utf-8")
    listing_before = sorted(os.listdir(briefs))
    content_before = brief.read_bytes()

    log = tmp_path / "hopper_log.jsonl"
    ctx = EvalContext(today=dt.date(2027, 2, 1))
    decision = evaluate_brief(score=0.70, trigger="trigger: date >= 2027-01-01", ctx=ctx)
    assert decision.verdict == "kill"

    row = kill_eval.kill_brief(
        decision, brief_path=str(brief), brief_id="x", log_path=log,
        as_of=dt.date(2027, 2, 1),
    )
    assert row["event"] == "brief_killed"
    assert row["brief_path"] == str(brief)
    assert row["fired"] == ["date >= 2027-01-01"]
    assert row["margin"] == 0.05

    # kill = log event + state flag only: brief untouched, nothing created/moved
    assert brief.read_bytes() == content_before
    assert sorted(os.listdir(briefs)) == listing_before
    rows = HopperLog(log).rows()
    assert len(rows) == 1


def test_kill_brief_refuses_non_kill_verdict(tmp_path) -> None:
    decision = evaluate_brief(score=0.70, trigger=None, ctx=None)
    with pytest.raises(ValueError, match="refusing to log a kill"):
        kill_eval.kill_brief(
            decision, brief_path="p.md", brief_id=None, log_path=tmp_path / "log.jsonl"
        )


def test_cli_kill_dry_run_writes_nothing(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    briefs = tmp_path / "edges"
    briefs.mkdir()
    brief = briefs / "y-hypothesis.md"
    brief.write_text("# Edge Hypothesis: Y\n", encoding="utf-8")
    log = tmp_path / "hopper_log.jsonl"

    rc = kill_eval.main(
        ["kill", "--brief", str(brief), "--score", "0.10",
         "--trigger", "date >= 2027-01-01", "--as-of", "2027-02-01",
         "--log", str(log), "--dry-run"]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "VERDICT kill" in out
    assert "dry-run" in out
    assert not log.exists()  # nothing written


def test_cli_kill_writes_row_gate_only(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    briefs = tmp_path / "edges"
    briefs.mkdir()
    brief = briefs / "z-hypothesis.md"
    brief.write_text("# Edge Hypothesis: Z\n", encoding="utf-8")
    log = tmp_path / "hopper_log.jsonl"

    rc = kill_eval.main(
        ["kill", "--brief", str(brief), "--score", "0.10",
         "--as-of", "2026-11-17", "--log", str(log)]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "VERDICT kill margin=-0.550" in out
    assert "logged:" in out
    rows = HopperLog(log).rows()
    assert len(rows) == 1 and rows[0]["event"] == "brief_killed"


def test_cli_kill_keep_writes_nothing(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "hopper_log.jsonl"
    rc = kill_eval.main(
        ["kill", "--brief", "w.md", "--score", "0.80", "--as-of", "2026-11-17",
         "--log", str(log)]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "VERDICT keep" in out
    assert "no brief_killed row written" in out
    assert not log.exists()


# ──────────────────── intake / list / status end-to-end ────────────────────


def _write_sidecar(tmp_path, briefs) -> str:
    log = tmp_path / "hopper_log.jsonl"
    rows = [
        {
            "ts": "2026-11-16T15:30:00+00:00", "event": "brief_created",
            "lifecycle": "ACTIVE", "brief_id": "tsmom-daily",
            "brief_path": str(briefs / "tsmom-hypothesis.md"),
            "lane": "outside-method-intake-wave1", "author": "satsuki",
            "initial_score": 0.48, "gate": 0.65,
            "kill_trigger": "date >= 2027-06-30",
        },
        {
            "ts": "2026-11-16T15:31:00+00:00", "event": "brief_created",
            "lifecycle": "ACTIVE", "brief_id": "dead-edge",
            "brief_path": str(briefs / "dead-hypothesis.md"),
            "initial_score": 0.30, "gate": 0.65,
            "kill_trigger": "forward_test_trade_count >= 50",
        },
    ]
    log.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8"
    )
    return str(log)


def _intake_fixture(tmp_path):
    briefs = tmp_path / "docs" / "edges"
    briefs.mkdir(parents=True)
    (briefs / "tsmom-hypothesis.md").write_text("# Edge Hypothesis: TSMOM\n")
    (briefs / "dead-hypothesis.md").write_text("# Edge Hypothesis: DEAD\n")
    (briefs / "unlogged-hypothesis.md").write_text("# Edge Hypothesis: U\n")
    return briefs, _write_sidecar(tmp_path, briefs)


def test_intake_per_brief_verdicts(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    briefs, log = _intake_fixture(tmp_path)
    rc = kill_eval.main(["intake", "--dir", str(briefs), "--log", log, "--as-of", "2026-11-17"])
    out = capsys.readouterr().out
    assert rc == 0
    # scored wave-1 briefs: gate verdicts with margin (triggers not fired vs pinned clock)
    assert f"VERDICT kill margin=-0.170 score=0.480 gate=0.65 band=human_gate trigger=not_fired brief={briefs / 'tsmom-hypothesis.md'}" in out
    assert "VERDICT kill margin=-0.350 score=0.300" in out  # dead-edge, unresolvable trigger
    # pre-Edge brief without a sidecar row: honest unscored, never a made-up gate call
    assert "VERDICT unscored margin=n/a score=n/a" in out
    assert "trigger=none" in out
    assert "INTAKE total=3" in out
    assert "unscored=1" in out
    assert "lint=0" in out


def test_intake_cites_lint_error_and_continues(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed sidecar trigger is cited per-brief; the batch never aborts."""
    briefs = tmp_path / "docs" / "edges"
    briefs.mkdir(parents=True)
    (briefs / "good-hypothesis.md").write_text("# Edge Hypothesis: GOOD\n")
    (briefs / "bad-hypothesis.md").write_text("# Edge Hypothesis: BAD\n")
    log = tmp_path / "hopper_log.jsonl"
    rows = [
        {
            "ts": "2026-11-16T15:30:00+00:00", "event": "brief_created",
            "brief_id": "good", "brief_path": str(briefs / "good-hypothesis.md"),
            "initial_score": 0.30, "kill_trigger": "date >= 2027-06-30",
        },
        {
            "ts": "2026-11-16T15:31:00+00:00", "event": "brief_created",
            "brief_id": "bad", "brief_path": str(briefs / "bad-hypothesis.md"),
            "initial_score": 0.40,
            "kill_trigger": "research.x.record_count < 36 month-end windows",
        },
    ]
    log.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8"
    )
    rc = kill_eval.main(["intake", "--dir", str(briefs), "--log", str(log), "--as-of", "2026-11-17"])
    captured = capsys.readouterr()
    out = captured.out
    assert rc == 0
    assert "VERDICT lint_error margin=n/a score=0.400" in out
    assert "trigger=malformed" in out
    assert "non-boolean prose" in out  # lint detail cited, not swallowed
    assert "VERDICT kill margin=-0.350 score=0.300" in out  # good brief still evaluated
    assert "INTAKE total=2" in out
    assert "lint=1" in out
    assert "Traceback" not in captured.err
    assert "Traceback" not in out


def test_status_counts(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    briefs, log = _intake_fixture(tmp_path)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "ts": "2026-11-17T00:00:00+00:00", "event": "brief_killed",
            "brief_path": str(briefs / "dead-hypothesis.md"), "brief_id": "dead-edge",
            "verdict": "kill", "killed_by": "test",
        }, sort_keys=True) + "\n")
    rc = kill_eval.main(["status", "--dir", str(briefs), "--log", log])
    out = capsys.readouterr().out
    assert rc == 0
    assert "STATUS briefs=3 scored=2 with_trigger=2 killed=1 active=2 log_rows=3" in out


def test_list_state(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    briefs, log = _intake_fixture(tmp_path)
    rc = kill_eval.main(["list", "--dir", str(briefs), "--log", log])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tsmom-hypothesis.md  state=ACTIVE score=0.480 trigger=yes last=brief_created" in out
    assert "unlogged-hypothesis.md  state=ACTIVE score=n/a trigger=no last=unlogged" in out
    assert "LIST total=3 logged=2" in out


def test_eval_with_context_file(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    ctx_file = tmp_path / "ctx.json"
    ctx_file.write_text(
        json.dumps({"today": "2026-06-01", "metrics": {"forward_test_trade_count": 51}})
    )
    rc = kill_eval.main(
        ["eval", "--trigger", "trigger: forward_test_trade_count >= 50",
         "--as-of", "2026-11-17", "--context", str(ctx_file)]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "TRIGGER fired fired=True" in out
    assert "PRED fired" in out


def test_score_requires_as_of_with_trigger() -> None:
    with pytest.raises(SystemExit):
        kill_eval.main(["score", "--brief", "b.md", "--trigger", "date >= 2027-01-01"])


def test_score_sidecar_trigger_without_as_of_lint_errors(tmp_path, capsys) -> None:
    """LOW-1 (card 4bdde205 item 3): ``score --brief`` where the SIDEcar row
    carries a kill_trigger but no --as-of used to hit the unhandled
    ValueError traceback (rin live-repro). Same determinism rule as an
    explicit --trigger: lint-style stderr error, exit 2, no traceback."""
    log = tmp_path / "hopper_log.jsonl"
    row = {
        "ts": "2026-11-16T15:30:00+00:00",
        "event": "brief_created",
        "lifecycle": "ACTIVE",
        "brief_id": "w",
        "brief_path": "w.md",
        "initial_score": 0.48,
        "kill_trigger": "date >= 2027-01-01",
    }
    log.write_text(json.dumps(row, sort_keys=True) + "\n", encoding="utf-8")
    rc = kill_eval.main(["score", "--brief", "w.md", "--log", str(log)])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.err.startswith("LINT ERROR")
    assert "--as-of" in captured.err
    assert "Traceback" not in captured.err
