"""Scoped regression test — duckdb 2.0.0 / Python 3.14 teardown segfault + RLIMIT confounder.

Card f636b7b0. Findings encoded here (AC1 evidence, 2026-11-29, repo venv
Python 3.14.4 + duckdb 2.0.0):

- Uncapped RLIMIT_AS: in-process duckdb connect/select/close is teardown-safe
  (20 consecutive cycles exit 0, no SIGSEGV).
- Finite RLIMIT_AS (e.g. 2GB via ``ulimit -v`` from the external gate
  wrapper): allocation failures during ``duckdb.connect`` poison the engine;
  the interpreter segfaults (SIGSEGV, rc -11 / 139) at teardown — even if the
  cap is lifted before ``close()``. A single connect/close suffices.

The cap source is the external ``ulimit -v`` wrapper in the gate environment
(phase-4 postmortem data/bqes2/efdc0d3b.../postmortem.md, workspace repo);
tests/conftest.py carries no RLIMIT logic. Supported combination is
documented in requirements.txt / requirements-duckdb.txt (duckdb==2.0.0,
uncapped or sufficiently generous address space).

All probes run as one-shot subprocesses on tmp_path databases so a segfault
is observable as a returncode and never crashes this test process. The live
data/ayumi_market.duckdb is never touched.
"""

from __future__ import annotations

import resource
import subprocess
import sys
import tempfile
from pathlib import Path


def _run_probe(db_name: str, cycles: int = 1) -> subprocess.CompletedProcess[str]:
    """Run the connect/select/close probe as an isolated subprocess."""
    script = (
        "import duckdb, tempfile, os, sys\n"
        "for i in range(int(sys.argv[2])):\n"
        "    p = os.path.join(tempfile.mkdtemp(), sys.argv[1])\n"
        "    c = duckdb.connect(p)\n"
        '    c.sql("select 1")\n'
        "    c.close()\n"
        'print("OK")\n'
    )
    return subprocess.run(
        [sys.executable, "-c", script, db_name, str(cycles)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _rlimit_as_bytes() -> int:
    soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
    return -1 if soft == resource.RLIM_INFINITY else soft


def test_teardown_subprocess_clean_exit(tmp_path: Path) -> None:
    """Uncapped: connect/select/close exits 0 with no SIGSEGV (rc -11)."""
    if _rlimit_as_bytes() != -1:
        # A finite cap in this environment reintroduces the known confounder;
        # the capped behaviour is covered by test_capped_probe_records_outcome.
        pass  # still run: the probe result is recorded either way
    result = _run_probe("clean_teardown.duckdb", cycles=20)
    assert result.returncode == 0, (
        f"probe rc={result.returncode} (negative => signal; -11 = SIGSEGV)\n"
        f"stderr:\n{result.stderr[-2000:]}"
    )
    assert "OK" in result.stdout


def test_rlimit_confounder_documented(tmp_path: Path, capsys: object) -> None:
    """Record the environment's RLIMIT_AS state for gate visibility.

    If a finite cap is present, the single-cycle probe's outcome is recorded
    but only asserted to not hang/timeout — a nonzero/SIGSEGV rc under a cap
    is the known, documented confounder (see module docstring), not a
    regression of this suite.
    """
    cap_bytes = _rlimit_as_bytes()
    result = _run_probe("documented_probe.duckdb", cycles=1)
    if cap_bytes == -1:
        assert result.returncode == 0, result.stderr[-2000:]
    else:
        print(
            f"RLIMIT_AS finite ({cap_bytes} bytes): probe rc={result.returncode} "
            "(documented RLIMIT/teardown confounder, card f636b7b0)"
        )
        assert result.returncode != -9, "probe was OOM-killed (SIGKILL): stop-and-escalate"
