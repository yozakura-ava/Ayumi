"""FX symbol-swap semantic port (DEBT-2a, card 15ddb9d9) — runner-side suite.

Ported from the parked openclaw branch ava/fx-symbol-threading @ dd4cd850e12
(cards eeffd2a4 / b718f0b1 / a4dc64b0 / 1fa4bfcb), adapted onto Ayumi's own
hopper code — NOT a byte-copy. Covers:

  * runner claim path: the envelope symbol is validated (``validate_entry``)
    and receipted, but the fanout stage argv carries NO ``--symbol`` /
    ``--spread-stats`` — Ayumi resolves the symbol from ``grid['symbol']``
    inside run_fanout (card 929ae3b9 grid-governs-symbol), so the argv
    threading of the f3c reference is deliberately absent;
  * pip-size authority: the canonical map is run_fanout's SYMBOL_PIP_SIZE
    (fail-loud unknown); the stats table's ``pip_size`` field is never
    consumed, so the reference's runner-side pre-flight gate has no
    counterpart here — no silent-default hazard exists to guard;
  * ``validate_entry`` uppercase-alphanumeric symbol guard (card 929ae3b9);
  * receipt symbol fields (symbol/entry_symbol, wave_summary_symbol) in the
    d604239a key order — run-summary symbol authoritative, envelope symbol
    advisory, XAUUSD legacy default;
  * fanout-side contract (card 929ae3b9): resolve_symbol grid-governs +
    fail-loud unknown; stats_path_for per-symbol ONE-table files + main's
    default-table override; validate_frozen fail-loud drift (symbol
    included); spread_for_tf floor keyed by the wave symbol.

  Provenance (card 8269954c): the original port targeted the openclaw
  reference API (``grid_symbol=``/``frozen_path=`` kwargs, runner-side
  pre-flight) which NEVER existed in Ayumi — ``git log -S`` is empty across
  all branches, and this suite predates scripts/factory/run_fanout.py. The
  11 failures were pre-existing test debt, not the tier-0 merge 018661d8
  (which only added tier0_* functions); the failing tests were re-targeted
  onto the shipped contract rather than the code being reshaped.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta as _td, timezone
from pathlib import Path

import pytest

from forex_bot.hopper import runner as runner_mod
from forex_bot.hopper.runner import HopperRunner, validate_entry
from forex_bot.utils.pip_value import pip_value_for_symbol

REPO = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO / "src" / "forex_bot" / "hopper" / "runner.py"

_SPEC = importlib.util.spec_from_file_location(
    "run_fanout_sym", REPO / "scripts" / "factory" / "run_fanout.py"
)
rf = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("run_fanout_sym", rf)
_SPEC.loader.exec_module(rf)


# -------------------------------------- d604239a receipt contract fixtures
EXPECTED_RECEIPT_KEYS = [
    "schema", "wave_id", "symbol", "entry_symbol", "finished_utc",
    "out_dir", "source", "gates", "staged_config", "mode",
]
EXPECTED_SUMMARY_KEYS = [
    "candidates_completed", "go_nogo_passed", "wave_summary_symbol",
]
EXPECTED_GATES_STATIC_KEYS = [
    "ftmo_qualified", "ftmo_qualified_ids", "optuna", "demo_wiring",
]
EXPECTED_RECEIPT_SCHEMA = "hopper_wave_receipt_v1"
EXPECTED_SYMBOL_ERROR = (
    "symbol must be an uppercase alphanumeric instrument code (e.g. GBPUSD)"
)
QUALIFIED_IDS = ["fx-eurusd-kzb20261103b-100", "fx-eurusd-kzb20261103b-103"]


# ------------------------------------------------------------ shared harness
def _make_entry(tmp_path: Path, symbol: str | None = "EURUSD") -> Path:
    grid = {"version": 1, "symbol": symbol, "grid_math": {"candidate_count": 1},
            "candidates": []}
    gpath = tmp_path / "grid_inline_src.json"
    gpath.write_text(json.dumps(grid), encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    entry = {
        "wave_id": "fx-test-wave",
        "data_dir": "data",
        "grid": {"path": str(gpath)},
    }
    if symbol is not None:
        entry["symbol"] = symbol
    p = tmp_path / "pending" / "fx-test-wave.json"
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(entry), encoding="utf-8")
    return p


def _isolate_runner(tmp_path, monkeypatch) -> HopperRunner:
    monkeypatch.setattr(runner_mod, "_REPO_ROOT", tmp_path)
    q = tmp_path / "hopper-queue"
    for name in ("PENDING", "ACTIVE", "DONE", "FAILED", "RECEIPTS"):
        monkeypatch.setattr(runner_mod, name, q / name.lower())
    monkeypatch.setattr(runner_mod, "STATE_FILE", q / "state.json")
    monkeypatch.setattr(runner_mod, "LOG_FILE", q / "hopper_log.jsonl")
    return HopperRunner(python_bin=sys.executable)


class _FakeArgs:
    holdout_frac = 0.2


def _fake_args(data_dir: Path):
    return _FakeArgs()


# ------------------------------------------------------------- runner argv
def test_runner_fanout_argv_grid_governs_symbol(tmp_path, monkeypatch):
    """Ayumi threads symbol via the GRID, not the fanout argv (card 929ae3b9).

    The openclaw reference port expected the runner to forward the envelope
    symbol as ``--symbol`` and pin ``--spread-stats``; Ayumi's shipped design
    keeps both out of the argv — run_fanout resolves the symbol from
    ``grid['symbol']`` (resolve_symbol) and selects the per-symbol stats
    table itself (main default override).
    """
    entry_path = _make_entry(tmp_path, "EURUSD")
    r = _isolate_runner(tmp_path, monkeypatch)
    captured: dict = {}

    class _AfterFanout(Exception):
        pass

    def fake_stage(wave_id, cur, stage, cmd):
        captured["stage"] = stage
        captured["cmd"] = list(cmd)
        if stage == "fanout":
            raise _AfterFanout()
        return "ok"

    monkeypatch.setattr(r, "_stage", fake_stage)
    try:
        r.process_wave(entry_path)
    except _AfterFanout:
        pass
    assert captured["stage"] == "fanout"
    argv = captured["cmd"]
    assert "--symbol" not in argv          # grid governs (resolve_symbol)
    assert "--spread-stats" not in argv    # fanout-side default override
    i = argv.index("--grid")               # the grid file is the symbol carrier
    assert argv[i + 1]


# -------------------------------------- canonical pip map (grid governs)
def test_resolve_symbol_grid_governs_fail_loud_unknown():
    """grid['symbol'] governs; an unknown symbol is FATAL, never a silent
    XAUUSD default (card 929ae3b9 — the anti-silent-default guarantee that
    the port's runner-side pre-flight gate provided in the reference)."""
    assert rf.resolve_symbol({"symbol": "EURUSD"}) == "EURUSD"
    assert rf.resolve_symbol({}) == "XAUUSD"  # legacy grids default
    with pytest.raises(SystemExit) as ei:
        rf.resolve_symbol({"symbol": "AAAZZZ"})
    assert ei.value.code == 2


def test_pip_size_for_canonical_map_fail_loud_unknown():
    """Pip sizes come from run_fanout's canonical SYMBOL_PIP_SIZE map;
    unknown symbols abort loud. Ayumi has no runner-side stats pre-flight
    because the stats table's pip_size field is never consumed — the cost
    model takes its pip size from pip_size_for(grid symbol)."""
    assert rf.pip_size_for("EURUSD") == 0.0001
    assert rf.pip_size_for("USDJPY") == 0.01
    assert rf.pip_size_for("XAUUSD") == 0.1
    with pytest.raises(SystemExit):
        rf.pip_size_for("AAAZZZ")


def test_canonical_pip_resolved_through_utils_map_not_a_local_copy():
    """DEBT-2a 'do NOT duplicate it': pip sizes come from
    forex_bot.utils.pip_value; the runner defines no SYMBOL_PIP_SIZE map."""
    assert pip_value_for_symbol("XAUUSD") == 0.1
    assert pip_value_for_symbol("USDJPY") == 0.01
    assert pip_value_for_symbol("EURUSD") == 0.0001
    assert not hasattr(runner_mod, "SYMBOL_PIP_SIZE")


def test_runner_has_no_stats_preflight_surface_by_design():
    """Negative surface pin: the runner-side pre-flight gate of the openclaw
    reference (cross_check_stats_pip / resolve_spread_stats_path) never
    existed in Ayumi — its absence IS the shipped contract (card 929ae3b9
    grid-governs-symbol; re-pinned by card 8269954c after the port suite
    was found testing a foreign API)."""
    assert not hasattr(runner_mod, "cross_check_stats_pip")
    assert not hasattr(runner_mod, "resolve_spread_stats_path")


# --------------------------------------- spread-stats default resolution
def test_fanout_selects_per_symbol_stats_table(tmp_path, capsys):
    """Per-symbol stats-table selection lives fanout-side: a non-XAUUSD grid
    on the default --spread-stats switches to
    data/spreads/<symbol>_spread_stats.json; XAUUSD keeps the legacy table."""
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps(
        {"version": 1, "symbol": "EURUSD", "grid_math": {"candidate_count": 1},
         "candidates": []}), encoding="utf-8")
    rc = rf.main(["--grid", str(grid), "--data-dir", str(tmp_path / "data"),
                  "--out-dir", str(tmp_path / "out")])
    assert rc == 2  # candidate-count mismatch: exits right after selection
    captured = capsys.readouterr().out
    assert "spread stats: per-symbol table ->" in captured
    assert "eurusd_spread_stats.json" in captured

    grid_x = tmp_path / "grid_xau.json"
    grid_x.write_text(json.dumps(
        {"version": 1, "symbol": "XAUUSD", "grid_math": {"candidate_count": 1},
         "candidates": []}), encoding="utf-8")
    rc = rf.main(["--grid", str(grid_x), "--data-dir", str(tmp_path / "data"),
                  "--out-dir", str(tmp_path / "out_x")])
    assert rc == 2
    assert "spread stats: per-symbol table" not in capsys.readouterr().out
    assert rf.stats_path_for("EURUSD") == "data/spreads/eurusd_spread_stats.json"
    assert rf.stats_path_for("XAUUSD") == rf.DEFAULT_STATS


# ------------------------------------------------- validate_entry guard
@pytest.mark.parametrize("bad", ["eurusd", "XauUsd", "XAU USD", "XAU-USD", 123])
def test_validate_entry_rejects_bad_symbols(tmp_path, bad):
    entry = {"wave_id": "w", "grid": {"inline": {}},
             "data_dir": str(tmp_path), "symbol": bad}
    assert validate_entry(entry) == EXPECTED_SYMBOL_ERROR


def test_validate_entry_accepts_valid_and_absent_symbols(tmp_path):
    base = {"wave_id": "w", "grid": {"inline": {}}, "data_dir": str(tmp_path)}
    assert validate_entry({**base, "symbol": "EURUSD"}) is None
    assert validate_entry({**base, "symbol": "XAUUSD"}) is None
    assert validate_entry(base) is None  # symbol stays optional


# ---------------------------------- receipt contract (d604239a key order)
def _receipt_dict_literal_keys() -> list[list]:
    tree = ast.parse(RUNNER_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "HopperRunner":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == "_receipt":
                    return [
                        [k.value if isinstance(k, ast.Constant) else None
                         for k in st.keys]
                        for st in ast.walk(fn) if isinstance(st, ast.Dict)
                    ]
    raise AssertionError("_receipt() not found in runner")


def test_receipt_keys_and_order_match_d604239a():
    """Structural: receipt/summary/gates key names + insertion order must
    match the d604239a contract (AST of this repo's own runner)."""
    dicts = _receipt_dict_literal_keys()
    receipt = next(d for d in dicts if "schema" in d)
    assert receipt == EXPECTED_RECEIPT_KEYS
    summary = next(d for d in dicts if "candidates_completed" in d)
    assert summary == EXPECTED_SUMMARY_KEYS
    gates = next(d for d in dicts if "ftmo_qualified" in d)
    assert gates == [None] + EXPECTED_GATES_STATIC_KEYS  # **summary spread first


def _write_run_summary(out_dir: Path, symbol: str | None) -> None:
    payload = {"funnel": {"completed": 12, "passed_wf_go_nogo": 4}}
    if symbol is not None:
        payload["symbol"] = symbol
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "run_summary.json").write_text(json.dumps(payload), encoding="utf-8")


def test_receipt_emitted_keys_order_and_ids_pass_through(tmp_path, monkeypatch):
    r = _isolate_runner(tmp_path, monkeypatch)
    out_dir = tmp_path / "out"
    _write_run_summary(out_dir, "EURUSD")
    receipt = r._receipt(
        "bymatch-wave",
        {"wave_id": "bymatch-wave", "symbol": "EURUSD", "source": "debt-2a"},
        out_dir, {"qualified": QUALIFIED_IDS}, "skipped (0 qualifiers)", "n/a")

    path = tmp_path / "hopper-queue" / "receipts" / "bymatch-wave.json"
    assert path.exists()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert list(receipt.keys()) == EXPECTED_RECEIPT_KEYS
    assert list(on_disk.keys()) == EXPECTED_RECEIPT_KEYS  # order survives write
    assert list(receipt["gates"].keys()) == (
        EXPECTED_SUMMARY_KEYS + EXPECTED_GATES_STATIC_KEYS)
    assert json.dumps(receipt["gates"]["ftmo_qualified_ids"]) == json.dumps(QUALIFIED_IDS)
    assert receipt["symbol"] == "EURUSD"          # summary symbol authoritative
    assert receipt["entry_symbol"] == "EURUSD"
    assert receipt["gates"]["wave_summary_symbol"] == "EURUSD"
    assert receipt["schema"] == EXPECTED_RECEIPT_SCHEMA


def test_receipt_symbol_falls_back_to_entry_then_default(tmp_path, monkeypatch):
    r = _isolate_runner(tmp_path, monkeypatch)
    out_dir = tmp_path / "out2"

    _write_run_summary(out_dir, None)  # no summary symbol
    receipt = r._receipt("wave-gbp", {"wave_id": "wave-gbp", "symbol": "GBPUSD"},
                         out_dir, {"qualified": []}, "n/a", "n/a")
    assert receipt["symbol"] == "GBPUSD"          # envelope advisory used
    assert receipt["entry_symbol"] == "GBPUSD"

    receipt = r._receipt("wave-legacy", {"wave_id": "wave-legacy"},
                         out_dir, {"qualified": []}, "n/a", "n/a")
    assert receipt["symbol"] == "XAUUSD"          # legacy default
    assert receipt["entry_symbol"] is None


# ---------------- fanout-side contract (card 929ae3b9 grid-governs) ----
def test_load_or_freeze_uses_symbol_csv_paths(tmp_path, monkeypatch):
    """symbol='EURUSD' resolves EURUSD_<TF>_full.csv and freezes symbol."""
    from forex_bot.backtest.types import Bar

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    csv = data_dir / "EURUSD_M15_full.csv"
    bars = [Bar(time=datetime(2026, 1, 1, tzinfo=timezone.utc) + _td(minutes=15 * i),
                open=1.1, high=1.1, low=1.1, close=1.1, volume=1)
            for i in range(40)]
    monkeypatch.setattr(rf, "load_bars", lambda p: bars)
    csv.write_text("x", encoding="utf-8")  # existence + md5 only
    stats = tmp_path / "stats.json"
    stats.write_text(json.dumps(
        {"symbol": "EURUSD", "pip_size": 0.0001,
         "per_timeframe": {"M15": {"spread_pips": {"p90": 1.0}, "n": 10}}}),
        encoding="utf-8")
    grid = tmp_path / "grid.json"
    grid.write_text("{}", encoding="utf-8")

    rf.SYMBOL = "EURUSD"
    cfg = rf.load_or_freeze_config(_fake_args(data_dir), grid, stats, data_dir,
                                   ["M15"], symbol="EURUSD")
    assert cfg["symbol"] == "EURUSD"
    assert cfg["data"]["M15"]["path"] == str(csv)


def test_fail_loud_frozen_symbol_mismatch(capsys):
    """Frozen-config symbol drift aborts loud — in validate_frozen.

    The port expected load_or_freeze_config(frozen_path=...) to check the
    frozen symbol; that kwarg never existed in Ayumi (git -S: absent on all
    branches). Resume validation compares whole frozen configs — symbol
    included — and exits 2 on any drift.
    """
    with pytest.raises(SystemExit) as ei:
        rf.validate_frozen({"symbol": "XAUUSD"}, {"symbol": "GBPUSD"})
    assert ei.value.code == 2
    out = capsys.readouterr().out
    assert "XAUUSD" in out and "GBPUSD" in out

    rf.validate_frozen({"symbol": "EURUSD"}, {"symbol": "EURUSD"})  # no raise


def test_default_symbol_is_xauusd_for_legacy_callers():
    """A fresh run_fanout process defaults to XAUUSD (legacy callers)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO / "src" / "forex_bot"),
                                         str(REPO / "src"),
                                         env.get("PYTHONPATH", "")])
    code = (
        "import importlib.util,sys;spec=importlib.util.spec_from_file_location("
        "'rf','scripts/factory/run_fanout.py');m=importlib.util.module_from_spec(spec);"
        "spec.loader.exec_module(m);print(m.SYMBOL)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=str(REPO), env=env)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "XAUUSD"


def test_spread_missing_pip_size_inert_floor_follows_wave_symbol():
    """The stats table's pip_size field is unconsumed under the ONE-table
    contract: spread_for_tf reads only per-TF p90/n; the provisional floor
    is keyed by the WAVE symbol (FX tables 0.0 floor; XAUUSD:M15 keeps the
    3.0 bootstrap). The port's missing-pip_size SystemExit targeted a
    hazard class that does not exist in Ayumi's spread pipeline."""
    stats = {"per_timeframe": {"M15": {"spread_pips": {"p90": 1.0}, "n": 10}}}

    fx = rf.spread_for_tf(stats, "M15", symbol="EURUSD")
    assert fx["effective_pips"] == 1.0          # measured p90 governs
    assert fx["provisional_floor_pips"] == 0.0  # no FX floor entry

    xau = rf.spread_for_tf(stats, "M15", symbol="XAUUSD")
    assert xau["provisional_floor_pips"] == 3.0
    assert xau["effective_pips"] == 3.0         # max(p90, floor)


def test_spread_floor_follows_wave_symbol_not_table_label():
    """ONE-table semantics: the stats JSON's own 'symbol' field is not
    consulted — table selection is by path (stats_path_for, frozen as
    stats_source in run_config) and the provisional floor is keyed by the
    wave symbol argument. The port's in-table symbol-mismatch backstop
    never existed in run_fanout (git -S: absent on all branches)."""
    stats = {"symbol": "GBPUSD",  # deliberately mislabeled table
             "per_timeframe": {"M15": {"spread_pips": {"p90": 1.0}, "n": 10}}}
    result = rf.spread_for_tf(stats, "M15", symbol="EURUSD")
    assert result["stats_p90_pips"] == 1.0
    assert result["provisional_floor_pips"] == 0.0
    assert result["effective_pips"] == 1.0
