"""Unit tests for hypothesis-batch intake (card 62a42987).

Covers: batch validator accept/refuse with first-bad-field naming (D1/D2),
the MIN_HYPOTHESES_PER_BATCH minimum on both sides (D3), the live-queue
guard (D4: nothing is written under data/hopper-queue when a scratch
output directory is given), and real conversion end-to-end (D5).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from forex_bot.hopper.brief_schema import (
    MIN_HYPOTHESES_PER_BATCH,
    BriefLintError,
    validate_hypothesis_batch,
)
from forex_bot.hopper.hypothesis_intake import convert_ledger, convert_rows


def make_row(i: int = 0) -> dict:
    return {
        "id": f"F-test-{i:03d}",
        "statement": f"Hypothesis statement {i} with a testable claim.",
        "source_ref": "test-source#row",
        "readout": "kill if forward PF < 1.0 after 50 trades",
    }


def make_batch(n: int = MIN_HYPOTHESES_PER_BATCH) -> dict:
    return {
        "schema": "hypothesis_batch",
        "version": 1,
        "rows": [make_row(i) for i in range(n)],
    }


# --- D1: a valid batch is accepted ----------------------------------------


def test_valid_batch_accepted():
    validate_hypothesis_batch(make_batch())


# --- D2: each missing required field is refused with that field named -----


@pytest.mark.parametrize(
    "top_key",
    ["schema", "version", "rows"],
)
def test_missing_top_level_key_refused_with_name(top_key):
    batch = make_batch()
    del batch[top_key]
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert top_key in str(exc.value)


@pytest.mark.parametrize(
    "row_key",
    ["id", "statement", "source_ref", "readout"],
)
def test_missing_row_key_refused_with_name(row_key):
    batch = make_batch()
    del batch["rows"][3][row_key]
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert f"rows[3].{row_key}" in str(exc.value)


def test_empty_row_value_refused_with_name():
    batch = make_batch()
    batch["rows"][2]["readout"] = ""
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "rows[2].readout" in str(exc.value)


def test_unknown_extra_top_level_key_refused_with_name():
    batch = make_batch()
    batch["extra"] = "nope"
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "extra" in str(exc.value)


def test_unknown_extra_row_key_refused_with_name():
    batch = make_batch()
    batch["rows"][1]["notes"] = "nope"
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "rows[1].notes" in str(exc.value)


def test_wrong_schema_value_refused_with_name():
    batch = make_batch()
    batch["schema"] = "something_else"
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "schema" in str(exc.value)


def test_wrong_version_value_refused_with_name():
    batch = make_batch()
    batch["version"] = 2
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "version" in str(exc.value)


def test_rows_not_a_list_refused_with_name():
    batch = make_batch()
    batch["rows"] = "nope"
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "rows" in str(exc.value)


# --- D3: the minimum, on both sides ---------------------------------------


def test_exactly_minimum_rows_passes():
    assert len(make_batch()["rows"]) == MIN_HYPOTHESES_PER_BATCH
    validate_hypothesis_batch(make_batch())


def test_one_below_minimum_refused_naming_rows():
    batch = make_batch()
    batch["rows"].pop()
    assert len(batch["rows"]) == MIN_HYPOTHESES_PER_BATCH - 1
    with pytest.raises(BriefLintError) as exc:
        validate_hypothesis_batch(batch)
    assert "rows" in str(exc.value)


# --- D4: the live-queue guard --------------------------------------------


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def test_no_write_to_live_queue_when_scratch_dir_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Point the "repo root" the module could resolve at a temporary copy
    # that contains a live queue mirror; nothing may appear in it.
    repo = tmp_path / "repo"
    queue = repo / "data" / "hopper-queue"
    queue.mkdir(parents=True)
    (queue / "sentinel.json").write_text("{}")
    before = _tree(repo)
    monkeypatch.chdir(repo)

    out_dir = tmp_path / "scratch-out"
    rows = [
        {
            "finding_id": f"F-guard-{i:03d}",
            "statement": "Guard fixture hypothesis with a testable claim.",
            "recorded_from": "guard lane",
            "retest_trigger": "+500 trades",
        }
        for i in range(MIN_HYPOTHESES_PER_BATCH + 3)
    ]
    written = convert_rows(rows, out_dir)
    assert written and all(p.exists() for p in written)
    assert all(p.resolve().is_relative_to(out_dir.resolve()) for p in written)

    after = _tree(repo)
    assert after == before, f"live queue mirror changed: {after ^ before}"


def test_output_dir_is_required(tmp_path: Path):
    rows = [
        {
            "finding_id": f"F-req-{i}",
            "statement": "s",
            "recorded_from": "l",
            "retest_trigger": "r",
        }
        for i in range(MIN_HYPOTHESES_PER_BATCH)
    ]
    with pytest.raises(TypeError):
        convert_rows(rows)  # type: ignore[call-arg]


# --- Rework r1: keep the public wrapper wired (finding 1) -----------------


def test_split_header_fields_public_wrapper_matches_private():
    from forex_bot.hopper.brief_schema import _split_header_fields, split_header_fields

    text = """**UUID:** abc-123
**Source generator:** G1

## HYPOTHESIS
Body line.
"""
    assert split_header_fields(text) == _split_header_fields(text)
    assert split_header_fields(text)["UUID"] == "abc-123"


# --- D5: converter output passes the validator ----------------------------


def test_converter_writes_batches_that_validate(tmp_path: Path):
    fixture = tmp_path / "ledger.json"
    ledger_rows = []
    for i in range(MIN_HYPOTHESES_PER_BATCH + 5):
        ledger_rows.append(
            {
                "finding_id": f"F-fixture-{i:03d}",
                "statement": f"Fixture hypothesis {i}: the gate does not restore viability.",
                "recorded_from": "wave-test lane",
                "retest_trigger": "+500 post-recording trades OR tape extension",
                "status_at_recording": "NEW",
            }
        )
    # one unusable row (no retest_trigger) must be skipped
    bad_row: dict[str, Any] = {
        "finding_id": "F-bad",
        "statement": "x",
        "recorded_from": "l",
        "retest_trigger": None,
    }
    ledger_rows.append(bad_row)
    fixture.write_text(json.dumps({"findings": ledger_rows}))

    out_dir = tmp_path / "batches"
    written = convert_ledger(fixture, out_dir)
    assert written
    seen = 0
    for path in written:
        batch = json.loads(path.read_text())
        validate_hypothesis_batch(batch)  # must not raise
        assert batch["schema"] == "hypothesis_batch"
        assert batch["version"] == 1
        seen += len(batch["rows"])
    assert seen == MIN_HYPOTHESES_PER_BATCH + 5
    for path in written:
        assert path.resolve().is_relative_to(out_dir.resolve())


def test_converter_refuses_source_below_minimum(tmp_path: Path):
    fixture = tmp_path / "ledger.json"
    ledger_rows = [
        {
            "finding_id": f"F-short-{i}",
            "statement": "s",
            "recorded_from": "l",
            "retest_trigger": "r",
        }
        for i in range(MIN_HYPOTHESES_PER_BATCH - 1)
    ]
    fixture.write_text(json.dumps({"findings": ledger_rows}))
    out_dir = tmp_path / "batches"
    with pytest.raises(BriefLintError) as exc:
        convert_ledger(fixture, out_dir)
    assert "rows" in str(exc.value)
    assert not out_dir.exists() or not any(out_dir.iterdir())
