"""Tests for the RSI-V2 deploy-completeness guard (card 64c714be).

Covers the 2026-11-24 20:05:20Z incident class: a deployed engine tree that
carries ``live_emission.py`` without its ``rsi_v2.*`` import closure
(artifacts.py / contract.py / __init__.py). The guard must be:

* static (AST walk only — target code is never imported or executed),
* dynamic (closure computed from the import graph; a hardcoded file list
  fails ``test_closure_is_dynamic``),
* read-only on both trees,
* loud (exit != 0 + stderr naming module + path) on partial deploys.

These tests exercise the guard via subprocess so exit codes and stderr are
the real contract surface.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "check_rsi_v2_deploy_closure.py"
PKG = REPO / "scripts" / "rsi_v2"


def _run_guard(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GUARD), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _make_tree(tmp_path: Path, files: dict[str, str]) -> Path:
    tree = tmp_path / "engine-tree"
    pkg = tree / "scripts" / "rsi_v2"
    pkg.mkdir(parents=True)
    for rel, content in files.items():
        (pkg / rel).write_text(content, encoding="utf-8")
    return tree


LIVE_EMITTER = """
from rsi_v2.artifacts import write_atomic
from rsi_v2.contract import TFT_SCHEMA
"""


def _hashes(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


# --- incident reproduction ---------------------------------------------------


def test_partial_deploy_detected(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """live_emission.py minus artifacts.py => exit != 0 naming module + path."""
    tree = _make_tree(
        tmp_path,
        {
            "live_emission.py": LIVE_EMITTER,
            "contract.py": "TFT_SCHEMA = 'x'\n",
            "__init__.py": "",
        },
    )
    proc = _run_guard("--target", str(tree))
    assert proc.returncode != 0
    assert "rsi_v2.artifacts" in proc.stderr
    assert str(tree / "scripts" / "rsi_v2" / "artifacts.py") in proc.stderr
    capsys.close()


def test_complete_tree_passes(tmp_path: Path):
    """Full closure => exit 0 with a summary naming member count."""
    tree = _make_tree(
        tmp_path,
        {
            "live_emission.py": LIVE_EMITTER,
            "artifacts.py": "def write_atomic(): ...\n",
            "contract.py": "TFT_SCHEMA = 'x'\n",
            "__init__.py": "",
        },
    )
    proc = _run_guard("--target", str(tree))
    assert proc.returncode == 0, proc.stderr
    assert "complete" in proc.stdout
    assert "3 modules" in proc.stdout  # live_emission + artifacts + contract


def test_repo_mode_self_check_passes():
    """--repo mode: the repo's own scripts/rsi_v2 closure is complete."""
    proc = _run_guard("--repo")
    assert proc.returncode == 0, proc.stderr
    assert "rsi_v2.live_emission" in proc.stdout


def test_missing_entry_is_loud(tmp_path: Path):
    """A tree without live_emission.py at all must fail loudly, not silently pass."""
    tree = _make_tree(tmp_path, {"contract.py": "TFT_SCHEMA = 'x'\n"})
    proc = _run_guard("--target", str(tree))
    assert proc.returncode != 0
    assert "live_emission" in proc.stderr


# --- dynamic closure ----------------------------------------------------------


def test_closure_is_dynamic(tmp_path: Path):
    """A NEW transitive rsi_v2.* import must be demanded without editing the guard.

    Injects live_emission -> helper -> ledger_v2 (deep in the graph). A guard
    with a hardcoded member list would pass this incomplete tree; the dynamic
    AST walk must fail it naming rsi_v2.ledger_v2.
    """
    tree = _make_tree(
        tmp_path,
        {
            "live_emission.py": "from rsi_v2.helper import thing\n",
            "helper.py": "from rsi_v2.ledger_v2 import append\n",
            "artifacts.py": "",
            "contract.py": "",
            "__init__.py": "",
        },
    )
    proc = _run_guard("--target", str(tree))
    assert proc.returncode != 0
    assert "rsi_v2.ledger_v2" in proc.stderr
    # shipping the injected module fixes it
    (tree / "scripts" / "rsi_v2" / "ledger_v2.py").write_text("def append(): ...\n")
    proc = _run_guard("--target", str(tree))
    assert proc.returncode == 0, proc.stderr


# --- safety properties ----------------------------------------------------------


def test_target_mode_is_static(tmp_path: Path):
    """Poisoned module that would crash/exit on import must NOT be executed.

    Verdict comes from the guard's exit code only: 0 on a complete tree whose
    modules would blow up if imported.
    """
    poison = "import sys\nsys.exit(97)\n"
    tree = _make_tree(
        tmp_path,
        {
            "live_emission.py": LIVE_EMITTER,
            "artifacts.py": poison,
            "contract.py": poison,
            "__init__.py": poison,
        },
    )
    proc = _run_guard("--target", str(tree))
    assert proc.returncode == 0, proc.stderr


def test_guard_is_read_only(tmp_path: Path):
    """No file in either tree changes across a guard run."""
    tree = _make_tree(
        tmp_path,
        {
            "live_emission.py": LIVE_EMITTER,
            "artifacts.py": "",
            "contract.py": "",
            "__init__.py": "",
        },
    )
    before_repo = _hashes(PKG)
    before_tree = _hashes(tree)
    assert _run_guard("--target", str(tree)).returncode == 0
    assert _run_guard("--repo").returncode == 0
    assert _hashes(PKG) == before_repo
    assert _hashes(tree) == before_tree


def test_target_without_package_is_error(tmp_path: Path):
    """An empty/foreign tree is a usage-level error (exit != 0, clear stderr)."""
    empty = tmp_path / "not-an-engine-tree"
    empty.mkdir()
    proc = _run_guard("--target", str(empty))
    assert proc.returncode != 0
    assert "rsi_v2" in proc.stderr


@pytest.mark.parametrize("mode", [["--repo"], ["--target", "/tmp"]])
def test_determinism(mode: list[str]):
    """Same verdict on repeated runs (no state, no randomness)."""
    a, b = _run_guard(*mode), _run_guard(*mode)
    assert a.returncode == b.returncode
    assert a.stdout == b.stdout
    assert a.stderr == b.stderr
