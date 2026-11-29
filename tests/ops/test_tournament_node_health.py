"""Scoped tests for the tournament node ops health check (card 81d7da29)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ops" / "tournament_node_health.py"

sys.path.insert(0, str(SCRIPT.parent))
import tournament_node_health as tn  # noqa: E402


def test_dns_failure_is_unreachable_not_crash():
    comp = tn.check_node_reachable("no-such-host.invalid", 1)
    assert comp["status"] == tn.UNREACHABLE
    assert comp["detail"]


def test_refused_connection_is_unreachable():
    comp = tn.check_node_reachable("127.0.0.1", 1, timeout=1.0)
    assert comp["status"] == tn.UNREACHABLE


def test_aggregate_precedence():
    comps = {
        "a": {"status": tn.UNREACHABLE, "detail": ""},
        "b": {"status": tn.FAIL, "detail": ""},
    }
    assert tn.aggregate(comps) == tn.UNREACHABLE
    assert tn.aggregate({"a": {"status": tn.FAIL, "detail": ""}}) == tn.FAIL
    assert tn.aggregate({"a": {"status": tn.DEGRADED, "detail": ""}}) == tn.DEGRADED
    assert tn.aggregate({"a": {"status": tn.OK, "detail": ""}}) == tn.OK


def test_heartbeat_and_alert_files(tmp_path):
    heartbeat = {"component": "tournament_node", "status": tn.UNREACHABLE}
    alert = dict(heartbeat)
    alert["alert"] = "x"
    written = tn.write_reports(tmp_path, heartbeat, alert)
    names = {p.name for p in written}
    assert names == {"tournament_node_heartbeat.json", "tournament_node_alert.json"}
    hb = json.loads((tmp_path / "tournament_node_heartbeat.json").read_text())
    assert hb["status"] == tn.UNREACHABLE
    af = json.loads((tmp_path / "tournament_node_alert.json").read_text())
    assert "alert" in af


def test_ok_writes_no_alert_file(tmp_path):
    heartbeat = {"component": "tournament_node", "status": tn.OK}
    written = tn.write_reports(tmp_path, heartbeat, None)
    assert [p.name for p in written] == ["tournament_node_heartbeat.json"]
    assert not (tmp_path / "tournament_node_alert.json").exists()


def test_cli_end_to_end_unreachable(tmp_path):
    """End-to-end: unreachable node => exit 2 + alert file on disk (fail-loud)."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--node-host", "127.0.0.1",
         "--node-port", "1", "--data-dir", str(tmp_path)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    af = json.loads((tmp_path / "tournament_node_alert.json").read_text())
    assert af["status"] == tn.UNREACHABLE
    assert "do NOT dispatch" in af["alert"]
