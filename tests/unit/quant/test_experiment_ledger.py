"""Tests for quant.experiment_ledger M3 re-instantiation (card 831566b1).

Experiment resourcing plan §0 precondition 1: every run records conditions
(instrument, timeframe, window, costs, comparison threshold, code
revision) and writes run-level events to a re-instantiated experiment
ledger; identifier continuity hypothesis -> run -> registry (B3 I-09/I-10).

All tests run against a tmp_path ledger (LEDGER_PATH/RUNS_DIR are
monkeypatched); the live data/research/experiment_ledger.jsonl is NEVER
touched.
"""
from __future__ import annotations

import json
import sys

import pytest

from quant import experiment_ledger as el
from quant.experiment_ledger import (
    ConditionsIncomplete,
    LedgerCorruptionError,
    RunPreambleError,
)


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """Point the module's LEDGER_PATH and RUNS_DIR at tmp_path."""
    ledger_path = tmp_path / "experiment_ledger.jsonl"
    runs_dir = tmp_path / "runs"
    monkeypatch.setattr(el, "LEDGER_PATH", ledger_path)
    monkeypatch.setattr(el, "RUNS_DIR", runs_dir)
    return ledger_path


def complete_conditions() -> dict:
    return {
        "instrument": "EURUSD",
        "timeframe": "M15",
        "window": {"start": "2020-01-01", "end": "2023-01-01"},
        "costs": {"spread": 0.0001, "slippage": 0.00002, "commission": 3.5},
        "comparison_threshold": 1.3,
    }


def _zero_rows(ledger_path) -> None:
    assert not ledger_path.exists() or el.read_rows(ledger_path) == []


class TestConditionsIncompleteRefusal:
    """Missing conditions fields are refused BEFORE any append (zero rows)."""

    @pytest.mark.parametrize("pop", [
        "instrument", "timeframe", "window", "costs", "comparison_threshold",
    ])
    def test_wrap_missing_field_refused_zero_rows(self, ledger_env, pop):
        conditions = complete_conditions()
        del conditions[pop]
        with pytest.raises(ConditionsIncomplete):
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", conditions=conditions)
        _zero_rows(ledger_env)
        assert not el.RUNS_DIR.exists()

    def test_wrap_no_conditions_refused_zero_rows(self, ledger_env):
        with pytest.raises(ConditionsIncomplete):
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", conditions=None)
        _zero_rows(ledger_env)

    @pytest.mark.parametrize("pop", ["spread", "slippage", "commission"])
    def test_admit_missing_cost_component_refused_zero_rows(
        self, ledger_env, pop
    ):
        conditions = complete_conditions()
        del conditions["costs"][pop]
        with pytest.raises(ConditionsIncomplete):
            el.admit_run_row({"event": "attempt_started", "run_id": "r1"},
                             conditions=conditions)
        _zero_rows(ledger_env)

    def test_admit_missing_window_end_refused_zero_rows(self, ledger_env):
        conditions = complete_conditions()
        del conditions["window"]["end"]
        with pytest.raises(ConditionsIncomplete):
            el.admit_run_row({"event": "attempt_started", "run_id": "r1"},
                             conditions=conditions)
        _zero_rows(ledger_env)


class TestCompleteAcceptance:
    """A complete conditions record is admitted with the full field set."""

    def test_wrap_complete_run_row_carries_all_fields(self, ledger_env):
        # Card 88900271: wrap() requires an instantiated ledger (init row).
        el.instantiate()
        rc = el.wrap(
            [sys.executable, "-c", "print('ok')"],
            experiment_id="E-M3", dataset_id="D-M3",
            dataset_fingerprint="fp", symbol="EURUSD", pip_size=0.0001,
            conditions=complete_conditions(),
            hypothesis_id="H-M3-01", candidate="SRMR+", lane="exploratory",
        )
        assert rc == 0
        rows = el.read_rows(ledger_env)
        # init row + attempt_started + terminal
        assert len(rows) == 3
        for row in rows[1:]:
            cond = row["conditions"]
            # All six stated-condition fields (code revision = code_commit).
            assert cond["instrument"] == "EURUSD"
            assert cond["timeframe"] == "M15"
            assert cond["window"] == {"start": "2020-01-01",
                                      "end": "2023-01-01"}
            assert cond["costs"] == {"spread": 0.0001, "slippage": 0.00002,
                                     "commission": 3.5}
            assert cond["comparison_threshold"] == 1.3
            assert row["code_commit"]
            # M1 pip-guard annotations ride together with conditions.
            assert row["verified_pip_size"] == 0.0001
            assert row["verified_symbol"] == "EURUSD"

    def test_wrap_start_and_terminal_identical_continuity(self, ledger_env):
        el.instantiate()
        el.wrap(
            [sys.executable, "-c", "print('ok')"],
            experiment_id="E-M3", dataset_id="D-M3",
            dataset_fingerprint="fp",
            conditions=complete_conditions(),
            hypothesis_id="H-M3-01", candidate="SRMR+", lane="exploratory",
        )
        rows = el.read_rows(ledger_env)
        start, terminal = rows[1], rows[2]
        assert start["event"] == "attempt_started"
        assert terminal["event"] == "completed"
        for field in ("experiment_id", "run_id", "hypothesis_id",
                      "candidate", "lane"):
            assert start[field] == terminal[field], field
        assert start["run_id"] == terminal["run_id"]
        assert start["conditions"] == terminal["conditions"]

    def test_admit_run_row_conditions_canonicalised(self, ledger_env):
        admitted = el.admit_run_row(
            {"event": "attempt_started", "run_id": "r1"},
            conditions=complete_conditions(),
        )
        assert set(admitted["conditions"]) == set(el.CONDITIONS_FIELDS)
        assert el.read_rows(ledger_env) == [admitted]


class TestInstantiate:
    """Idempotent single init row; garbage never extended silently."""

    def test_instantiate_fresh_then_idempotent_noop(self, ledger_env):
        first = el.instantiate(code_commit="abc123")
        assert first["status"] == "instantiated"
        assert first["init_row_count"] == 1
        rows = el.read_rows(ledger_env)
        assert len(rows) == 1
        assert rows[0]["event"] == "ledger-instantiated"
        assert rows[0]["code_commit"] == "abc123"
        assert rows[0]["schema_version"] == el.SCHEMA_VERSION

        second = el.instantiate(code_commit="zzz999")
        assert second["status"] == "already-instantiated"
        assert second["init_row_count"] == 1
        assert second["code_commit"] == "abc123"  # state unchanged
        assert len(el.read_rows(ledger_env)) == 1  # no second init row

    def test_instantiate_refuses_corrupted_partial_last_line(
        self, ledger_env
    ):
        el.instantiate()
        with ledger_env.open("a", encoding="utf-8") as fh:
            fh.write('{"event": "ledger-instan')  # partial/truncated line
        before = ledger_env.read_text(encoding="utf-8")
        with pytest.raises(LedgerCorruptionError):
            el.instantiate()
        assert ledger_env.read_text(encoding="utf-8") == before  # no append

    def test_instantiate_refuses_duplicate_init_rows(self, ledger_env):
        el.instantiate()
        dup = {"schema_version": el.SCHEMA_VERSION, "ts": "2026-12-07T00:00:00",
               "event": el.LEDGER_INIT_EVENT, "code_commit": "other"}
        with ledger_env.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dup, sort_keys=True) + "\n")
        with pytest.raises(LedgerCorruptionError):
            el.instantiate()

    def test_instantiate_refuses_rows_without_init(self, ledger_env):
        row = {"schema_version": el.SCHEMA_VERSION, "ts": "t",
               "event": "attempt_started", "run_id": "r1"}
        with ledger_env.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        with pytest.raises(LedgerCorruptionError):
            el.instantiate()


class TestReconcileExtensions:
    """reconcile flags conditions-less/hypothesis-less runs, dup init rows."""

    def _start_row(self, **extra) -> dict:
        row = {
            "schema_version": el.SCHEMA_VERSION, "ts": "t",
            "event": "attempt_started", "run_id": "r1",
            "experiment_id": "E", "hypothesis_id": None,
            "candidate": None, "lane": None, "code_commit": "c",
            "status": "running", "argv": [],
        }
        row.update(extra)
        return row

    def test_reconcile_flags_run_without_conditions_or_hypothesis(
        self, ledger_env
    ):
        el.instantiate()
        el.admit_run_row(self._start_row())  # raw M1 admission, no conditions
        rep = el.reconcile(ledger_env)
        issues = [a["issue"] for a in rep["anomalies"]]
        assert any("missing stated run conditions" in i for i in issues)
        assert any("missing hypothesis_id" in i for i in issues)
        assert rep["init_rows"] == 1
        assert rep["orphans_outcome_unknown"] == 1  # no terminal event

    def test_reconcile_flags_duplicate_init_rows(self, ledger_env):
        el.instantiate()
        dup = {"schema_version": el.SCHEMA_VERSION, "ts": "t",
               "event": el.LEDGER_INIT_EVENT, "code_commit": "c"}
        with ledger_env.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dup, sort_keys=True) + "\n")
        rep = el.reconcile(ledger_env)
        issues = [a["issue"] for a in rep["anomalies"]]
        assert any("duplicate ledger-instantiated" in i for i in issues)
        assert rep["init_rows"] == 2

    def test_reconcile_clean_run_not_flagged(self, ledger_env):
        el.instantiate()
        start = self._start_row(
            hypothesis_id="H-M3-01", conditions=complete_conditions())
        el.admit_run_row(start)
        terminal = dict(start, event="completed", status="completed")
        el.admit_run_row(terminal)
        rep = el.reconcile(ledger_env)
        assert rep["anomalies"] == []
        assert rep["paired"] == 1
        assert rep["init_rows"] == 1


class TestPipGuardPrecedence:
    """M1 pip guard still refuses unverified XAUUSD with full conditions."""

    def test_wrap_unverified_xauusd_refused_despite_conditions(
        self, ledger_env
    ):
        with pytest.raises(RunPreambleError):
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", symbol="XAUUSD",
                    pip_size=None, conditions=complete_conditions())
        _zero_rows(ledger_env)

    def test_admit_unverified_xauusd_refused_despite_conditions(
        self, ledger_env
    ):
        with pytest.raises(RunPreambleError):
            el.admit_run_row(
                {"event": "attempt_started", "run_id": "r1"},
                symbol="XAUUSD", pip_size=None,
                conditions=complete_conditions())
        _zero_rows(ledger_env)


class TestLedgerInitPrecondition:
    """Card 88900271 (review LOW): wrap() requires an instantiated ledger.

    Fail-loud AND fail-closed: a run attempted against a ledger with no
    'ledger-instantiated' init row is refused BEFORE any row is written and
    BEFORE the child process is spawned (zero rows, no child, no runs dir).
    """

    def test_wrap_refuses_uninstantiated_ledger_zero_rows(self, ledger_env):
        with pytest.raises(el.LedgerNotInstantiated):
            el.wrap([sys.executable, "-c", "print('should not run')"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", conditions=complete_conditions())
        _zero_rows(ledger_env)
        # No child was spawned: no runs dir was created.
        assert not el.RUNS_DIR.exists()

    def test_wrap_refusal_message_states_the_fix(self, ledger_env):
        with pytest.raises(el.LedgerNotInstantiated) as exc:
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", conditions=complete_conditions())
        msg = str(exc.value)
        assert "instantiate" in msg
        assert el.LEDGER_INIT_EVENT in msg

    def test_wrap_refuses_ledger_with_rows_but_no_init_row(self, ledger_env):
        row = {"schema_version": el.SCHEMA_VERSION, "ts": "t",
               "event": "attempt_started", "run_id": "r1"}
        with ledger_env.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        before = ledger_env.read_text(encoding="utf-8")
        with pytest.raises(el.LedgerNotInstantiated):
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", conditions=complete_conditions())
        # The pre-existing row is untouched and NO new row was appended.
        assert ledger_env.read_text(encoding="utf-8") == before

    def test_wrap_accepts_instantiated_ledger(self, ledger_env):
        el.instantiate()
        rc = el.wrap(
            [sys.executable, "-c", "print('ok')"],
            experiment_id="E-1", dataset_id="D-1",
            dataset_fingerprint="fp", conditions=complete_conditions(),
        )
        assert rc == 0
        events = [r["event"] for r in el.read_rows(ledger_env)]
        assert events == [el.LEDGER_INIT_EVENT, "attempt_started", "completed"]

    def test_conditions_refusal_takes_precedence_over_init_refusal(
        self, ledger_env
    ):
        # An incomplete conditions record is refused with
        # ConditionsIncomplete (the pre-existing fail-closed contract),
        # not LedgerNotInstantiated.
        conditions = complete_conditions()
        del conditions["timeframe"]
        with pytest.raises(ConditionsIncomplete):
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", conditions=conditions)
        _zero_rows(ledger_env)

    def test_pip_guard_refusal_takes_precedence_over_init_refusal(
        self, ledger_env
    ):
        # M1 pip guard precedence is preserved: an unverified XAUUSD run
        # still raises RunPreambleError (not LedgerNotInstantiated).
        with pytest.raises(RunPreambleError):
            el.wrap([sys.executable, "-c", "pass"],
                    experiment_id="E-1", dataset_id="D-1",
                    dataset_fingerprint="fp", symbol="XAUUSD",
                    pip_size=None, conditions=complete_conditions())
        _zero_rows(ledger_env)


class TestStartsWithoutInitReconciliation:
    """reconcile() reports attempt_started rows that precede the init row."""

    def _start_row(self, **extra) -> dict:
        row = {
            "schema_version": el.SCHEMA_VERSION, "ts": "t",
            "event": "attempt_started", "run_id": "r1",
            "experiment_id": "E", "hypothesis_id": "H-M3-01",
            "candidate": None, "lane": None, "code_commit": "c",
            "status": "running", "argv": [],
        }
        row.update(extra)
        return row

    def test_reconcile_counts_a_start_without_init(self, ledger_env):
        # A hand-crafted ledger: attempt_started BEFORE any init row.
        row = self._start_row(conditions=complete_conditions())
        with ledger_env.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        rep = el.reconcile(ledger_env)
        assert rep["init_rows"] == 0
        assert rep["starts_without_init"] == 1
        assert rep["starts_without_init_run_ids"] == ["r1"]

    def test_reconcile_clean_ledger_reports_zero_starts_without_init(
        self, ledger_env
    ):
        el.instantiate()
        el.admit_run_row(self._start_row(conditions=complete_conditions()))
        terminal = dict(self._start_row(conditions=complete_conditions()),
                        event="completed", status="completed")
        el.admit_run_row(terminal)
        rep = el.reconcile(ledger_env)
        assert rep["starts_without_init"] == 0
        assert rep["starts_without_init_run_ids"] == []

    def test_format_report_includes_the_starts_without_init_line(
        self, ledger_env
    ):
        el.instantiate()
        rep = el.reconcile(ledger_env)
        text = el.format_report(rep)
        assert "starts w/o init" in text
