"""Migration SQL shape tests for migrations/006_stats_persistence.sql
(card 06daf75c, HR5 scoped — hermetic, no DB connection).

Pins the contract the consumers depend on:
* src/tournament/stats_persistence.py INSERT column list + the
  ``uq_scorecard_runs`` unique constraint (idempotency).
* scorecard_evals / trial_returns child keys for the T6 DSR selection set.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "006_stats_persistence.sql"
)


@pytest.fixture(scope="module")
def sql() -> str:
    assert MIGRATION.exists(), f"migration file missing: {MIGRATION}"
    return MIGRATION.read_text(encoding="utf-8")


def _table_block(sql: str, table: str) -> str:
    m = re.search(
        rf"CREATE TABLE IF NOT EXISTS {table}\s*\((.*?)\n\);",
        sql,
        re.DOTALL,
    )
    assert m, f"CREATE TABLE block for {table} not found"
    return m.group(1)


# --- scorecard_runs: writer contract (stats_persistence.py) ---------------


def test_scorecard_runs_columns_match_writer(sql: str) -> None:
    block = _table_block(sql, "scorecard_runs")
    for col in (
        "source",
        "strategy_id",
        "symbol",
        "timeframe",
        "window_start",
        "window_end",
        "metrics",
        "payload",
        "content_hash",
    ):
        assert re.search(rf"^\s+{col}\b", block, re.MULTILINE), (
            f"scorecard_runs missing column {col} (writer INSERT list)"
        )


def test_scorecard_runs_jsonb_metrics_and_payload(sql: str) -> None:
    block = _table_block(sql, "scorecard_runs")
    assert re.search(r"metrics\s+jsonb", block)
    assert re.search(r"payload\s+jsonb", block)


def test_uq_scorecard_runs_constraint_shape(sql: str) -> None:
    assert "CONSTRAINT uq_scorecard_runs" in sql
    m = re.search(
        r"uq_scorecard_runs\s+UNIQUE\s*\(([^)]*)\)", sql, re.DOTALL
    )
    assert m, "uq_scorecard_runs UNIQUE key list not found"
    keys = [k.strip() for k in m.group(1).split(",")]
    assert keys == [
        "source",
        "strategy_id",
        "symbol",
        "timeframe",
        "content_hash",
    ], f"unique key mismatch: {keys}"


# --- children: scorecard_evals / trial_returns -----------------------------


def test_scorecard_evals_dsr_fields(sql: str) -> None:
    block = _table_block(sql, "scorecard_evals")
    for col in (
        "run_id",
        "gate",
        "candidate_id",
        "rank_in_cell",
        "p_value",
        "q_value",
        "bh_rejected",
        "bh_reject",
        "dsr_pvalue",
        "dsr_alpha",
        "n_trials_cell",
        "n_trials_selection",
        "n_obs",
        "observed_sr_per_bar",
        "observed_sr_annual",
    ):
        assert re.search(rf"^\s+{col}\b", block, re.MULTILINE), (
            f"scorecard_evals missing column {col}"
        )


def test_scorecard_evals_default_gate(sql: str) -> None:
    assert "DEFAULT 'dsr_bh_fdr_selection_set'" in sql


def test_children_reference_scorecard_runs_with_cascade(sql: str) -> None:
    for child in ("scorecard_evals", "trial_returns"):
        assert re.search(
            rf"REFERENCES scorecard_runs\(id\) ON DELETE CASCADE",
            _table_block(sql, child),
        ), f"{child} must cascade-delete from scorecard_runs"


def test_children_have_idempotency_unique_keys(sql: str) -> None:
    assert re.search(r"uq_scorecard_evals\s+UNIQUE", sql)
    assert re.search(r"uq_trial_returns\s+UNIQUE", sql)


# --- safety / idempotency of the migration itself --------------------------


def test_migration_is_idempotent_and_transactional(sql: str) -> None:
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 4  # ledger + 3 tables
    assert "BEGIN;" in sql
    assert sql.rstrip().endswith("COMMIT;")
    assert not re.search(r"\bDROP\s+(TABLE|INDEX|DATABASE|SCHEMA)\b", sql, re.IGNORECASE), (
        "migration must contain no destructive statements"
    )


def test_migration_registers_ledger_row(sql: str) -> None:
    assert "'006_stats_persistence'" in sql
    assert "schema_migrations" in sql
