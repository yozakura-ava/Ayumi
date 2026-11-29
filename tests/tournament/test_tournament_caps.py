"""Caps-wrapper fail-loud tests — card 980a0289 (R2 + card-creation amendment 1).

``scripts/run_tournament_capped.sh`` must refuse to start a tournament
unless the cap slice is active (fail-loud, non-zero exit, no run), and its
``--print-command`` dry run must wire the scope to the cap slice and the
repo runner without executing anything.

All tests are hermetic: they never touch the real slice
(``AYUMI_TOURNAMENT_SLICE`` points at a name that cannot exist) and never
execute the tournament harness.
"""

import os
import subprocess
import sys
from pathlib import Path

from _project_root import PROJECT_ROOT

WRAPPER = PROJECT_ROOT / "scripts" / "run_tournament_capped.sh"
MISSING_SLICE = "ayumi-tournament-caps-selftest-missing.slice"
# A real, executable interpreter dir (the pytest venv bin — no resolve():
# the venv python is itself a symlink into /usr/bin, where bare `python`
# does not exist) so the venv precondition passes and the slice guard is
# what actually fires.
REAL_VENV_BIN = str(Path(sys.executable).parent)


def _run_wrapper(*args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "AYUMI_TOURNAMENT_SLICE": MISSING_SLICE,
        "AYUMI_TOURNAMENT_VENV": REAL_VENV_BIN,
    }
    # Hermeticity: drop ambient DSN wiring so the resolution under test is
    # deterministic regardless of the host shell (card 6f56c63e).
    env.pop("AYUMI_DATABASE_URL", None)
    env.pop("AYUMI_DISABLE_DB_PERSIST", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(WRAPPER), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def test_wrapper_refuses_to_start_without_slice() -> None:
    """Card 980a0289 fail-loud guard: no active cap slice -> non-zero exit, no run."""
    proc = _run_wrapper("--symbol", "XAUUSD", "--timeframe", "H1")
    assert proc.returncode != 0, f"wrapper started without the cap slice: {proc.stdout!r}"
    combined = (proc.stdout + proc.stderr).lower()
    assert MISSING_SLICE in combined, "refusal must name the missing cap slice"
    assert "TOURNAMENT_OK" not in combined


def test_wrapper_refuses_without_venv_python(tmp_path: Path) -> None:
    """Precondition guard fires before any execution when the interpreter is missing."""
    proc = _run_wrapper(
        "--symbol",
        "XAUUSD",
        extra_env={"AYUMI_TOURNAMENT_VENV": str(tmp_path / "no-such-venv" / "bin")},
    )
    assert proc.returncode != 0
    combined = (proc.stdout + proc.stderr).lower()
    assert "venv" in combined, "refusal must point at the missing venv python"
    assert "TOURNAMENT_OK" not in combined


def test_print_command_targets_slice_and_runner_without_executing() -> None:
    """--print-command dry run: argv targets cap slice + repo runner; nothing executes."""
    assert os.access(WRAPPER, os.X_OK), "wrapper must stay executable"
    fake_venv = "/opt/fake-venv/bin"
    proc = _run_wrapper(
        "--print-command",
        "--symbol",
        "XAUUSD",
        "--timeframe",
        "H1",
        extra_env={"AYUMI_TOURNAMENT_VENV": fake_venv},
    )
    assert proc.returncode == 0
    lines = proc.stdout.splitlines()
    assert "systemd-run" in lines and "--scope" in lines
    assert f"--slice={MISSING_SLICE}" in lines
    assert f"{fake_venv}/python" in lines
    assert any(line.endswith("scripts/run_tournament.py") for line in lines)
    assert "--symbol" in lines and "XAUUSD" in lines
    assert "TOURNAMENT_OK" not in proc.stdout


# --- Card 6f56c63e: AYUMI_DATABASE_URL wiring into transient runs --------

def _write_env(tmp_path: Path, keys: dict[str, str]) -> Path:
    root = tmp_path / "canonical"
    root.mkdir()
    env_file = root / ".env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in keys.items()), encoding="utf-8")
    return root


def test_dsn_source_prefers_caller_env(tmp_path: Path) -> None:
    """A caller-provided AYUMI_DATABASE_URL must be passed through untouched."""
    proc = _run_wrapper(
        "--print-dsn-source",
        extra_env={
            "AYUMI_DATABASE_URL": "postgresql://caller@example/db",
            "AYUMI_BROKER_ROOT": str(tmp_path),
        },
    )
    assert proc.returncode == 0
    assert "DSN_SOURCE=caller_env" in proc.stdout
    assert "postgresql://caller@example/db" not in proc.stdout


def test_dsn_source_honors_explicit_persist_optout(tmp_path: Path) -> None:
    """AYUMI_DISABLE_DB_PERSIST=1 is the documented explicit opt-out."""
    proc = _run_wrapper(
        "--print-dsn-source",
        extra_env={
            "AYUMI_DISABLE_DB_PERSIST": "1",
            "AYUMI_BROKER_ROOT": str(tmp_path),
        },
    )
    assert proc.returncode == 0
    assert "DSN_SOURCE=disabled_optout" in proc.stdout


def test_dsn_source_resolves_canonical_env_discrete_vars(tmp_path: Path) -> None:
    """Canonical .env discrete AYUMI_PG* vars are the wiring source (card 6f56c63e)."""
    root = _write_env(
        tmp_path,
        {
            "AYUMI_PGHOST": "db.example.internal",
            "AYUMI_PGPORT": "5432",
            "AYUMI_PGDATABASE": "ayumi",
            "AYUMI_PGUSER": "ayumi_writer",
            "AYUMI_PGPASSWORD": "s3cret-value",
        },
    )
    proc = _run_wrapper("--print-dsn-source", extra_env={"AYUMI_BROKER_ROOT": str(root)})
    assert proc.returncode == 0
    assert f"DSN_SOURCE=canonical_env ({root}/.env)" in proc.stdout
    # The secret value must never be echoed by the dry run.
    assert "s3cret-value" not in proc.stdout


def test_dsn_source_none_when_env_incomplete(tmp_path: Path) -> None:
    """Missing discrete vars resolve to NONE (the exec path dies loudly there)."""
    root = _write_env(tmp_path, {"AYUMI_PGHOST": "db.example.internal"})
    proc = _run_wrapper("--print-dsn-source", extra_env={"AYUMI_BROKER_ROOT": str(root)})
    assert proc.returncode == 0
    assert "DSN_SOURCE=NONE" in proc.stdout


def test_wrapper_script_declares_dsn_resolution_order() -> None:
    """HR50 pin: the wrapper documents caller-env > opt-out > canonical .env."""
    text = WRAPPER.read_text(encoding="utf-8")
    assert "AYUMI_BROKER_ROOT" in text
    assert "AYUMI_DISABLE_DB_PERSIST" in text
    assert "AYUMI_DATABASE_URL" in text
