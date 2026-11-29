#!/usr/bin/env python3
"""Tournament node ops health check (card 81d7da29, scope 4).

Runs on any host with the Ayumi repo; probes the tournament node surface and
writes a heartbeat + alert file under data/ops/ so the dispatcher turn can
observe engine state without SSH-ing to the node.

Checks (each contributes a component status):
- node_reachable: TCP connect to node host/port, or --probe-cmd exiting 0.
- bars_db: DuckDB bars file present (+ H1 freshness when duckdb importable).
- runner_cli: tournament CLI --help runs cleanly from the local repo copy.

Output:
- data/ops/tournament_node_heartbeat.json  (always written)
- data/ops/tournament_node_alert.json      (written only when status != OK)

Exit codes: 0 OK, 1 DEGRADED, 2 UNREACHABLE/FAIL (alert-worthy).

Nothing here sends orders or mutates trading state; read-only plus two JSON
files under data/ops/.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OK = "OK"
DEGRADED = "DEGRADED"
UNREACHABLE = "UNREACHABLE"
FAIL = "FAIL"


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check_node_reachable(host: str, port: int, timeout: float = 3.0) -> dict[str, Any]:
    """TCP reachability probe; DNS failure is UNREACHABLE, not a traceback."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return {"status": UNREACHABLE, "detail": f"dns: {exc}", "host": host, "port": port}
    last_err = ""
    for fam, _type, _proto, _canon, sockaddr in infos:
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(sockaddr)
            return {"status": OK, "detail": "tcp connect ok", "host": host, "port": port}
        except OSError as exc:
            last_err = str(exc)
    return {"status": UNREACHABLE, "detail": last_err or "no route", "host": host, "port": port}


def check_probe_cmd(probe_cmd: str, timeout: float = 10.0) -> dict[str, Any]:
    """Alternate reachability probe: a shell command exiting 0."""
    try:
        proc = subprocess.run(
            probe_cmd, shell=True, timeout=timeout, capture_output=True, text=True
        )
    except subprocess.TimeoutExpired:
        return {"status": UNREACHABLE, "detail": f"probe timed out after {timeout}s"}
    if proc.returncode == 0:
        return {"status": OK, "detail": "probe exit 0"}
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return {
        "status": UNREACHABLE,
        "detail": f"probe exit {proc.returncode}: {tail[-1] if tail else 'no output'}",
    }


def check_bars_db(db_path: str) -> dict[str, Any]:
    """Bars DB presence + freshness (best-effort; duckdb optional on host)."""
    p = Path(db_path)
    if not p.is_file():
        return {"status": DEGRADED, "detail": f"bars db missing: {db_path}"}
    try:
        import duckdb  # type: ignore import-not-found
    except ImportError:
        return {
            "status": DEGRADED,
            "detail": f"bars db present ({db_path}); duckdb not importable on this host",
        }
    try:
        con = duckdb.connect(str(p), read_only=True)
        row = con.execute(
            "SELECT symbol, count(*), max(timestamp_utc) FROM bars "
            "WHERE timeframe='H1' GROUP BY symbol ORDER BY symbol"
        ).fetchall()
        con.close()
    except Exception as exc:  # noqa: BLE001 - probe must never crash the checker
        return {"status": DEGRADED, "detail": f"bars query failed: {exc}"}
    return {"status": OK, "detail": {"symbols_h1": [list(r) for r in row]}}


def check_runner_cli(repo_root: Path, python_bin: str = sys.executable) -> dict[str, Any]:
    """Tournament CLI --help sanity (local repo copy)."""
    cli = repo_root / "scripts" / "run_tournament.py"
    if not cli.is_file():
        return {"status": FAIL, "detail": f"missing {cli}"}
    try:
        proc = subprocess.run(
            [python_bin, str(cli), "--help"],
            timeout=30, capture_output=True, text=True, cwd=str(repo_root),
        )
    except subprocess.TimeoutExpired:
        return {"status": FAIL, "detail": "run_tournament --help timed out"}
    if proc.returncode != 0 or "run_tournament" not in (proc.stdout or ""):
        return {"status": FAIL, "detail": f"--help exit {proc.returncode}"}
    return {"status": OK, "detail": "cli --help ok"}


def aggregate(components: dict[str, dict[str, Any]]) -> str:
    statuses = [c["status"] for c in components.values()]
    if UNREACHABLE in statuses:
        return UNREACHABLE
    if FAIL in statuses:
        return FAIL
    if DEGRADED in statuses:
        return DEGRADED
    return OK


def write_reports(
    data_dir: Path, heartbeat: dict[str, Any], alert: dict[str, Any] | None
) -> list[Path]:
    data_dir.mkdir(parents=True, exist_ok=True)
    written = []
    hb = data_dir / "tournament_node_heartbeat.json"
    hb.write_text(json.dumps(heartbeat, indent=2, default=str) + "\n")
    written.append(hb)
    if alert is not None:
        af = data_dir / "tournament_node_alert.json"
        af.write_text(json.dumps(alert, indent=2, default=str) + "\n")
        written.append(af)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tournament_node_health",
        description="Tournament node ops health check; heartbeat + alert JSON under data/ops/.",
    )
    parser.add_argument("--node-host", default="ava-worker-local")
    parser.add_argument("--node-port", type=int, default=8787)
    parser.add_argument("--bars-db", default=None, help="DuckDB bars path")
    parser.add_argument("--probe-cmd", default=None, help="alternate reachability probe (exit 0 = reachable)")
    parser.add_argument("--data-dir", default=None, help="override data/ops dir (default <repo>/data/ops)")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    here = Path(__file__).resolve()
    repo_root = here.parent.parent.parent
    data_dir = Path(args.data_dir) if args.data_dir else repo_root / "data" / "ops"

    components: dict[str, dict[str, Any]] = {}
    if args.probe_cmd:
        components["node_reachable"] = check_probe_cmd(args.probe_cmd)
    else:
        components["node_reachable"] = check_node_reachable(args.node_host, args.node_port)
    if args.bars_db:
        components["bars_db"] = check_bars_db(args.bars_db)
    components["runner_cli"] = check_runner_cli(repo_root)

    status = aggregate(components)
    heartbeat = {
        "component": "tournament_node",
        "status": status,
        "checked_at_utc": _utcnow_iso(),
        "components": components,
    }
    alert = None
    if status != OK:
        alert = dict(heartbeat)
        alert["alert"] = (
            "tournament node health check failed - see components; "
            "do NOT dispatch tournament runs until node_reachable is OK"
        )

    written = write_reports(data_dir, heartbeat, alert)

    if not args.quiet:
        print(f"tournament_node_health: {status} at {heartbeat['checked_at_utc']}")
        for name, comp in components.items():
            print(f"  {name}: {comp['status']} - {comp['detail']}")
        for w in written:
            print(f"  wrote {w}")

    return {OK: 0, DEGRADED: 1}.get(status, 2)


if __name__ == "__main__":
    sys.exit(main())
