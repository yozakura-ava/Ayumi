"""Card 0dc139a3: run_test_scope.sh must pin a pytest CONSOLE SCRIPT.

Evidence lineage: card ee2932e2 builder DEBT finding — the historical bare
interpreter `python3 -m pytest` is a silent void when the ambient python3
lacks the venv's pytest module. These tests exercise the resolution contract:

  1. TEST_SCOPE_PY_PYTEST override (must be an executable file) wins.
  2. $AYUMI_ROOT/.venv/bin/pytest is used when no override is set.
  3. Every failure path exits non-zero with a loud, clear stderr message.

Everything runs against a throwaway AYUMI_ROOT with a stub cpu_guard and a
stub pytest console script, so no real pytest or guard is invoked here and
nothing touches canonical paths.
"""

import os
import shlex
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "run_test_scope.sh"

STUB_GUARD = """#!/usr/bin/env bash
# Stub cpu_guard: drop the "AGENT --" prefix and exec the resolved command.
shift 2
exec "$@"
"""


def _make_stub_pytest(tmp_path: Path, name: str = "pytest") -> Path:
    """A fake pytest console script that records its argv and exits 0."""
    stub = tmp_path / name
    marker = tmp_path / f"{name}.invoked"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf \'%s\\n\' "$@" >> {shlex_quote(str(marker))}\n'
        "exit 0\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def shlex_quote(s: str) -> str:
    return shlex.quote(s)


def _write_trivial_test(repo: Path) -> Path:
    tests_dir = repo / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    test_file = tests_dir / "test_trivial_smoke.py"
    test_file.write_text("def test_trivial():\n    assert True\n")
    return test_file


def _run(repo: Path, *args: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("TEST_SCOPE_PY_PYTEST", None)
    env.update(env_extra)
    guard = repo / "stub_guard.sh"
    guard.write_text(STUB_GUARD)
    guard.chmod(guard.stat().st_mode | stat.S_IXUSR)
    env["CPU_GUARD_SCRIPT"] = str(guard)
    env["CPU_GUARD_AGENT"] = "test-runner"
    env["AYUMI_ROOT"] = str(repo)
    return subprocess.run(  # noqa: S603 - fixed argv, no untrusted input
        ["/bin/bash", str(SCRIPT), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_override_used_when_executable(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    stub = _make_stub_pytest(repo)
    test_file = _write_trivial_test(repo)
    result = _run(
        repo,
        str(test_file.relative_to(repo)),
        "--collect-only",
        env_extra={"TEST_SCOPE_PY_PYTEST": str(stub)},
    )
    assert result.returncode == 0, result.stderr
    marker = repo / "pytest.invoked"
    assert marker.exists(), "stub pytest was never invoked"


def test_override_nonexecutable_fails_loud(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    bad = repo / "not_pytest"
    bad.write_text("not executable")
    test_file = _write_trivial_test(repo)
    result = _run(
        repo,
        str(test_file.relative_to(repo)),
        env_extra={"TEST_SCOPE_PY_PYTEST": str(bad)},
    )
    assert result.returncode != 0
    assert "TEST_SCOPE_PY_PYTEST" in result.stderr
    assert "not an executable pytest console script" in result.stderr


def test_venv_pytest_resolved_without_override(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    stub = _make_stub_pytest(repo)
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_pytest = venv_bin / "pytest"
    stub_content = stub.read_text()
    # Rewrite the marker path (it referenced the old stub location).
    venv_pytest.write_text(
        stub_content.replace(str(repo / "pytest.invoked"), str(repo / ".venv" / "pytest.invoked"))
    )
    venv_pytest.chmod(venv_pytest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    test_file = _write_trivial_test(repo)
    result = _run(repo, str(test_file.relative_to(repo)), env_extra={})
    assert result.returncode == 0, result.stderr
    assert (repo / ".venv" / "pytest.invoked").exists(), "venv console script not invoked"
    assert "python3 -m pytest" not in result.stdout


def test_no_pytest_fails_loud(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    test_file = _write_trivial_test(repo)
    result = _run(repo, str(test_file.relative_to(repo)), env_extra={})
    assert result.returncode != 0
    assert "no pytest console script found" in result.stderr
    assert "TEST_SCOPE_PY_PYTEST" in result.stderr


def test_resolution_error_is_loud_not_silent(tmp_path):
    """Regression for ee2932e2: failure must not be a silent void."""
    repo = tmp_path / "repo"
    repo.mkdir()
    test_file = _write_trivial_test(repo)
    result = _run(
        repo,
        str(test_file.relative_to(repo)),
        env_extra={"TEST_SCOPE_PY_PYTEST": str(repo / "missing" / "pytest")},
    )
    assert result.returncode != 0
    assert result.stderr.strip(), "silent failure (the ee2932e2 defect shape)"
