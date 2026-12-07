"""I-14 zero-signal guard + full-window wiring tests (card 88900271).

Card 88900271-4441-46fc-a3c3-6ba76ca038e2 (reina sprint
reina-2026-12-07-005, BQES-SH).  The runner
``scripts/rsi_cycle_runner_stageb.py`` gains:

* an explicit ``--full-window`` flag that wires the aa278334
  ``full_window=True`` admission override into the experiment harness
  path (fail-loud BEFORE any cell runs), and
* an I-14 zero-signal guard: a cell that produced NO signals fails the
  cycle loudly (the review JSON is still written; ``main()`` returns
  non-zero), waivable only via the explicit ``--allow-zero-signals``
  flag.

The runner script is imported via ``importlib.util.spec_from_file_location``
so no package import is needed (the script lives under ``scripts/``, not a
package).  The lane scan itself is a PURE helper in the runner, so it is
unit-tested directly here; the CLI wiring is pinned by source assertions
(the same style as the repo's other runner-source tests).

This file lives under ``data/bqes2/<card>/`` (the manifest-compliant home
for new guard tests) and never writes into ``data/``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
RUNNER_PATH = REPO / "scripts" / "rsi_cycle_runner_stageb.py"


def _load_runner():
    """Import the runner script by path (no package import required)."""
    spec = importlib.util.spec_from_file_location(
        "rsi_cycle_runner_stageb_88900271", RUNNER_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)
    return mod


@pytest.fixture(scope="module")
def runner():
    return _load_runner()


def _cell(signals: int) -> dict:
    return {"signal_count": signals, "trades": {"count": signals}}


# ── 1. Pure lane scan (the guard's decision function) ────────────────────────


class TestZeroSignalLaneScan:
    """zero_signal_lanes(): cells with signal_count == 0, sorted, pure."""

    def test_no_zero_signal_cells_returns_empty(self, runner):
        cells = {"a@IS": _cell(3), "b@OOS": _cell(1)}
        assert runner.zero_signal_lanes(cells) == []

    def test_zero_signal_cells_are_named(self, runner):
        cells = {"a@IS": _cell(3), "b@OOS": _cell(0), "c@IS": _cell(0)}
        assert runner.zero_signal_lanes(cells) == ["b@OOS", "c@IS"]

    def test_result_is_sorted_and_deterministic(self, runner):
        cells = {"z@IS": _cell(0), "a@IS": _cell(0), "m@OOS": _cell(2)}
        assert runner.zero_signal_lanes(cells) == ["a@IS", "z@IS"]

    def test_missing_signal_count_is_treated_as_zero(self, runner):
        # A cell that never reported a signal count produced no signals.
        assert runner.zero_signal_lanes({"x@IS": {}}) == ["x@IS"]

    def test_scan_is_pure(self, runner):
        cells = {"a@IS": _cell(0), "b@IS": _cell(1)}
        before = {k: dict(v) for k, v in cells.items()}
        runner.zero_signal_lanes(cells)
        assert cells == before


# ── 2. CLI wiring: loud fail + explicit waiver ───────────────────────────────


class TestGuardCliWiring:
    """The runner exposes --allow-zero-signals and fails loud on zero cells."""

    def test_runner_source_declares_the_waiver_flag(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert "--allow-zero-signals" in src
        assert "args.allow_zero_signals" in src

    def test_runner_source_records_zero_signal_lanes_in_cycle_findings(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert '"zero_signal_lanes"' in src
        assert '"zero_signal_waiver"' in src
        assert '"loud_fail"' in src

    def test_runner_source_returns_non_zero_on_zero_signal_lanes(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert "if zero_lanes and not args.allow_zero_signals:" in src
        assert "return 3" in src

    def test_runner_source_writes_the_review_json_before_failing(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        # The review JSON is written BEFORE the non-zero return.
        write_at = src.index("_atomic_write_text(out, json.dumps(review, indent=2)")
        fail_at = src.index("if zero_lanes and not args.allow_zero_signals:")
        assert write_at < fail_at


# ── 3. Full-window wiring (aa278334 finally has a production caller) ─────────


class TestFullWindowWiring:
    """--full-window wires full_window=True into the admission gate."""

    def test_runner_imports_data_admission(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert "from forex_bot import data_admission" in src

    def test_runner_calls_assert_admitted_with_full_window(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert "data_admission.assert_admitted(" in src
        assert "full_window=True" in src

    def test_runner_has_the_full_window_flag(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert '"--full-window"' in src

    def test_full_window_is_mutually_exclusive_with_max_bars(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert "mutually exclusive" in src
        assert "ap.error(" in src

    def test_full_window_gates_before_any_cell_runs(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        gate_at = src.index("data_admission.assert_admitted(")
        cells_at = src.index("cell, _ctx = run_cell(")
        assert gate_at < cells_at

    def test_full_window_records_bar_cap_null(self):
        src = RUNNER_PATH.read_text(encoding="utf-8")
        assert '"full_window": full_window' in src
        assert '"full_window_admission": full_window_admission' in src

    def test_zero_signal_helper_is_pure_and_importable(self, runner):
        assert callable(runner.zero_signal_lanes)
