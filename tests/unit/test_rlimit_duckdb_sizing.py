"""Regression tests — RLIMIT_AS sizing for duckdb lanes (card ce3d0cc7).

duckdb 2.0.0 + Python 3.14.4 segfaults (rc=139) at interpreter teardown when
RLIMIT_AS is finite below duckdb's connect-time address-space reservation
(2GB reproduces; 8GB floor is clean — probe evidence
workspace data/bqes2/f636b7b0-33c7-4433-9ae4-26db7678d402/evidence.md).

Fix under test: memory_capped() raises any requested cap to
DUCKDB_MIN_CAP_MB (8192 MB) whenever duckdb is already imported, while
non-duckdb runs keep the requested (smaller) cap — runaway protection intact.

All subprocess probes use tmp_path databases only; the live
data/ayumi_market.duckdb is never touched.
"""

import os
import resource
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_SRC = Path(__file__).resolve().parents[2] / "src" / "forex_bot"


def _run_probe(code: str, cap_mb: int) -> subprocess.CompletedProcess:
    """Run a one-shot probe subprocess under a finite RLIMIT_AS cap.

    The cap is applied via preexec_fn (in the child, before imports) so the
    duckdb engine starts — and ends — under the cap, exactly like the
    memory_capped() lanes that triggered the f636b7b0 finding.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_SRC) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        preexec_fn=lambda: resource.setrlimit(
            resource.RLIMIT_AS, (cap_mb * 1024 * 1024, resource.RLIM_INFINITY)
        ),
    )


class TestDuckdbCapSizing:
    def test_duckdb_under_memory_capped_floor_is_clean(self, tmp_path):
        """duckdb connect/sql/close inside memory_capped(mb=2048) exits 0.

        The manager must floor the requested 2048 MB to DUCKDB_MIN_CAP_MB
        because duckdb is imported in the process — the 2GB cap is the
        rc=139 configuration from the f636b7b0 probes.
        """
        db = tmp_path / "probe.duckdb"
        code = textwrap.dedent(
            f"""
            import duckdb, logging
            logging.basicConfig(level=logging.INFO)
            from common.resource_limits import memory_capped, DUCKDB_MIN_CAP_MB

            with memory_capped(mb=2048):
                soft, _ = resource.getrlimit(resource.RLIMIT_AS)
                assert soft == DUCKDB_MIN_CAP_MB * 1024 * 1024, (
                    "cap not floored for duckdb lane: %s" % (soft,)
                )
                con = duckdb.connect(str({str(db)!r}))
                con.execute("CREATE TABLE t AS SELECT range AS i FROM range(1000)")
                n = con.execute("SELECT count(*) FROM t").fetchone()[0]
                con.close()
            print("OK", n)
            """
        )
        # Grandfather `import resource` into the probe namespace.
        code = "import resource\n" + code
        proc = _run_probe(code, cap_mb=8192)
        assert proc.returncode == 0, (
            f"probe rc={proc.returncode} (segfault class is 139/-11)\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr[-2000:]}"
        )
        assert proc.stdout.strip().endswith("OK 1000")

    def test_non_duckdb_runaway_still_refused(self):
        """A memory-hungry non-duckdb subprocess is still refused under a
        small cap — the duckdb floor must not silently disable protection.
        """
        code = textwrap.dedent(
            """
            from common.resource_limits import memory_capped

            with memory_capped(mb=64):
                junk = bytearray(512 * 1024 * 1024)  # 512MB against a 64MB cap
            print("ALLOCATED")
            """
        )
        proc = _run_probe(code, cap_mb=8192)
        assert proc.returncode != 0, "512MB allocation survived a 64MB cap"
        assert "ALLOCATED" not in proc.stdout
        assert "MemoryError" in proc.stderr or "Traceback" in proc.stderr

    def test_effective_mb_no_duckdb_unchanged(self):
        """Without duckdb imported, requested caps pass through unchanged."""
        for mod in [m for m in list(sys.modules) if m == "duckdb"]:
            del sys.modules[mod]
        from common.resource_limits import _effective_mb

        assert _effective_mb(2048) == 2048
        assert _effective_mb(64) == 64
        assert _effective_mb(0) == 0

    def test_effective_mb_with_duckdb_floors(self):
        duckdb = pytest.importorskip("duckdb")
        import duckdb  # noqa: F811,F401  — must be in sys.modules for the floor

        from common.resource_limits import DUCKDB_MIN_CAP_MB, _effective_mb

        assert _effective_mb(2048) == DUCKDB_MIN_CAP_MB
        assert _effective_mb(DUCKDB_MIN_CAP_MB) == DUCKDB_MIN_CAP_MB
