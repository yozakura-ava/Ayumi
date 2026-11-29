"""Teething fixes (card b7c57464): runner spawn-env paths + optuna honest-empty.

Covers the two wave-teething failures from 2026-11-02:
  * demo_wiring rc=1 ModuleNotFoundError: No module named 'adapters'
    (runner spawned src-only PYTHONPATH; src/forex_bot was missing);
  * optuna stage rc=2 FATAL on waves whose qualifiers come from families
    outside the old wave-4-scoped default --families list (wave6 had 3 real
    confluence qualifiers), and rc=2 on genuinely zero-tunable selections
    (honest-empty must complete with rc=0 + receipt, not FAIL).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

from forex_bot.hopper import runner as runner_mod
from forex_bot.hopper.runner import HopperRunner

REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "optuna_walkforward_teething", REPO / "scripts" / "factory" / "optuna_walkforward.py"
)
ow = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("optuna_walkforward_teething", ow)
_SPEC.loader.exec_module(ow)


# ------------------------------------------------------------- spawn env paths
def test_spawn_pythonpath_includes_src_and_forex_bot(tmp_path, monkeypatch):
    """demo_wiring spawns `python -m forex_bot.run_wave5_paper_demo`; the
    `adapters` package resolves only when src/forex_bot is on PYTHONPATH too."""
    monkeypatch.setattr(runner_mod, "_REPO_ROOT", tmp_path)
    r = HopperRunner(python_bin=sys.executable)
    rc, out = r._spawn_subprocess(
        [sys.executable, "-c", "import os; print(os.environ.get('PYTHONPATH', ''))"],
        tmp_path,
    )
    assert rc == 0
    parts = out.strip().split(os.pathsep)
    assert str(tmp_path / "src") in parts
    assert str(tmp_path / "src" / "forex_bot") in parts


# --------------------------------------------------------- optuna honest empty
def _candidate(path: Path, *, family: str, go_nogo: bool) -> None:
    path.write_text(
        json.dumps({
            "schema": "fanout_candidate_v1",
            "status": "completed",
            "candidate_id": path.stem,
            "family": family,
            "walk_forward": {"go_nogo": go_nogo},
        }),
        encoding="utf-8",
    )


def _run_optuna(tmp_path: Path, cands: Path, families: str, out: Path) -> int:
    stats = tmp_path / "stats.json"
    stats.write_text("{}", encoding="utf-8")
    return ow.main([
        "--candidates-dir", str(cands),
        "--out-dir", str(out),
        "--spread-stats", str(stats),
        "--families", families,
    ])


def test_qualifiers_outside_requested_families_honest_empty_rc0(tmp_path, capsys):
    """The wave6 failure shape: completed go-no-go qualifiers exist but all in
    families the old default filter excluded -> now honest-empty rc=0."""
    cands = tmp_path / "cands"
    cands.mkdir()
    _candidate(cands / "c1.json", family="some_other_family_v1", go_nogo=True)
    out = tmp_path / "opt"
    rc = _run_optuna(tmp_path, cands, "killzone_momentum_grid_v1", out)
    assert rc == 0
    receipt = json.loads((out / "optuna_empty_receipt.json").read_text(encoding="utf-8"))
    assert receipt["schema"] == "wave4_optuna_empty_v1"
    assert receipt["counts"]["completed_go_nogo_artifacts"] == 1
    assert receipt["counts"]["selected"] == 0
    assert receipt["outcome"]["staged"] == 0
    assert "HONEST EMPTY" in capsys.readouterr().out


def test_zero_completed_gonogo_is_honest_empty_rc0(tmp_path, capsys):
    """Genuinely zero-qualifier wave: completed artifact, go_nogo False."""
    cands = tmp_path / "cands"
    cands.mkdir()
    _candidate(cands / "c1.json", family="donchian_breakout_grid_v1", go_nogo=False)
    out = tmp_path / "opt"
    rc = _run_optuna(tmp_path, cands, "all", out)
    assert rc == 0
    receipt = json.loads((out / "optuna_empty_receipt.json").read_text(encoding="utf-8"))
    assert receipt["counts"]["completed_go_nogo_artifacts"] == 0
    assert "HONEST EMPTY" in capsys.readouterr().out


def test_families_all_expansion_validates_clean(tmp_path):
    """--families all must pass family validation (expansion covers every
    FAMILY_GRIDS_ALL key) and land honest-empty on an empty candidates dir."""
    cands = tmp_path / "cands"
    cands.mkdir()
    out = tmp_path / "opt"
    rc = _run_optuna(tmp_path, cands, "all", out)
    assert rc == 0
    assert (out / "optuna_empty_receipt.json").exists()


def test_unknown_family_still_fails_loudly_rc2(tmp_path, capsys):
    """rc=2 stays reserved for real errors — unknown family must keep FATALing."""
    cands = tmp_path / "cands"
    cands.mkdir()
    rc = _run_optuna(tmp_path, cands, "not_a_real_family_v9", tmp_path / "opt")
    assert rc == 2
    assert "FATAL: unknown family" in capsys.readouterr().err
