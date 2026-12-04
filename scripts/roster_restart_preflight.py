#!/usr/bin/env python3
"""Roster restart preflight — run BEFORE any `systemctl --user stop/restart`
of an ayumi-demo-roster*.service unit.

Card ff44d3b8 (sprint 2026-12-03-ayumi-focus, part B). On 2026-12-04 a
phase-3 deploy stopped a healthy slot A roster and the restart then failed
closed because data/.credentials was missing (~6 min downtime, pending
orders live at the broker). This guard makes that sequence impossible:
a FAIL exits non-zero so `preflight && systemctl --user restart <unit>`
never stops a healthy roster with a broken credential state.

Checks (all against the LIVE tree, read-only):
  cred_store_exists    data/.credentials exists and is a regular file
  cred_store_parses    JSON parses and credentials version == 1
  cred_store_fields    the four required fields are non-empty
                       (client_id, client_secret, access_token, account_id —
                       the same fields src/forex_bot/run_wave5_paper_demo.py
                       requires)
  env_no_legacy_keys   no non-empty legacy CTRADER_OPENAPI_* entries in .env
                       (same gate the engine applies — RULE #2, card a5f8db22)
  roster_config_ok     the unit's ExecStart --config file exists and parses
                       as YAML mapping (path read from
                       `systemctl --user show -p ExecStart --value <unit>`)
  unit_active          the unit is currently active. NOT a FAIL: if the unit
                       is inactive the guard says so — running the restart
                       command then is a recovery start, not a restart.

Privacy (HR55): the script prints only check names / PASS / FAIL / the four
public field names when fields are missing. It NEVER prints, logs, or
returns credential values or any other credential key names.

Usage:
    roster_restart_preflight.py                       # slot A defaults
    roster_restart_preflight.py --unit ayumi-demo-roster-b.service
    roster_restart_preflight.py --live-tree /path/to/live/tree

Restart pattern (documented in docs/runbooks/demo-roster-deploy.md):
    scripts/roster_restart_preflight.py && systemctl --user restart ayumi-demo-roster.service

Exit codes: 0 PASS, 1 FAIL (blocked check names printed), 2 usage/systemd error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_LIVE_TREE = "/home/ava-agent/services/ayumi-engine"
DEFAULT_UNIT = "ayumi-demo-roster.service"
CREDENTIALS_VERSION = 1
REQUIRED_CREDENTIAL_FIELDS = (
    "client_id",
    "client_secret",
    "access_token",
    "account_id",
)
LEGACY_ENV_PREFIX = "CTRADER_OPENAPI_"

# Names are safe to print; they are structural, not secret material.
PRIVACY_NOTE = "preflight never prints credential values or key names beyond the four public fields"


def extract_config_path(exec_start_value: str) -> str | None:
    """Extract the --config path from a `systemctl show -p ExecStart --value`
    output string. Returns None if no --config argument is present."""
    m = re.search(r"--config[ =]([^ ;]+)", exec_start_value or "")
    return m.group(1) if m else None


def get_unit_config_path(unit: str) -> str:
    """Ask systemd for the unit's ExecStart and extract --config path.

    Raises SystemExit(2) on systemd failure or a missing --config argument.
    """
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "-p", "ExecStart", "--value", unit],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"FAIL: unit_execstart_query (systemctl error: {type(exc).__name__})", flush=True)
        raise SystemExit(2) from exc
    config_path = extract_config_path(out)
    if not config_path:
        print(f"FAIL: unit_execstart_query (no --config argument in ExecStart of {unit})", flush=True)
        raise SystemExit(2)
    return config_path


def unit_state(unit: str) -> str:
    """"active", "inactive", or "unknown" (systemd query failed)."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return "unknown"
    state = out.stdout.strip()
    if state == "active":
        return "active"
    if state in ("inactive", "failed"):
        return "inactive"
    return "unknown"


def check_credential_store(live_tree: Path) -> tuple[list[str], list[str]]:
    """Return (failed_check_names, missing_field_names). Never returns values."""
    failed: list[str] = []
    cred_path = live_tree / "data" / ".credentials"
    if not cred_path.exists() or not cred_path.is_file():
        return ["cred_store_exists"], []
    try:
        with open(cred_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return ["cred_store_parses"], []
    if not isinstance(data, dict) or data.get("version") != CREDENTIALS_VERSION:
        return ["cred_store_parses"], []
    missing = [
        name for name in REQUIRED_CREDENTIAL_FIELDS
        if not str(data.get(name, "") or "").strip()
    ]
    if missing:
        failed.append("cred_store_fields")
    return failed, missing


def check_legacy_env(live_tree: Path) -> list[str]:
    """Mirror of the engine gate: any non-empty legacy CTRADER_OPENAPI_* value
    in .env fails. Returns failed check names only (never key names/values)."""
    env_path = live_tree / ".env"
    if not env_path.exists():
        return []  # no .env is not a dual-source anomaly
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ["env_no_legacy_keys"]
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key.strip().startswith(LEGACY_ENV_PREFIX) and val.strip():
            return ["env_no_legacy_keys"]
    return []


def check_roster_config(config_path: str) -> list[str]:
    """Roster config file exists and parses as a YAML mapping."""
    path = Path(config_path)
    if not path.exists() or not path.is_file():
        return ["roster_config_exists"]
    try:
        import yaml  # deferred: --help must work without reading anything

        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception:
        return ["roster_config_parses"]
    if not isinstance(data, dict):
        return ["roster_config_parses"]
    return []


def run_checks(live_tree: Path, config_path: str) -> tuple[list[str], list[str]]:
    """Run all read-only checks. Returns (failed_check_names, notes)."""
    failed: list[str] = []
    notes: list[str] = []

    cred_failed, missing = check_credential_store(live_tree)
    failed.extend(cred_failed)
    if missing:
        # Public field names only (same names the engine prints on FATAL).
        notes.append("missing credential fields: " + ", ".join(missing))

    failed.extend(check_legacy_env(live_tree))
    failed.extend(check_roster_config(config_path))
    return failed, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Roster restart preflight (card ff44d3b8): verify the live tree is "
            "restart-safe BEFORE `systemctl --user stop/restart` of an "
            "ayumi-demo-roster*.service unit. Exit 0 only on PASS. "
            f"{PRIVACY_NOTE}."
        )
    )
    parser.add_argument(
        "--live-tree",
        default=DEFAULT_LIVE_TREE,
        help=f"live engine tree path (default {DEFAULT_LIVE_TREE})",
    )
    parser.add_argument(
        "--unit",
        default=DEFAULT_UNIT,
        help=f"systemd user unit (default {DEFAULT_UNIT})",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="override the roster config path (default: read from the unit's ExecStart)",
    )
    args = parser.parse_args(argv)

    live_tree = Path(args.live_tree).resolve()
    config_path = args.config if args.config else get_unit_config_path(args.unit)

    failed, notes = run_checks(live_tree, config_path)

    state = unit_state(args.unit)
    if state != "active":
        reason = (
            "is NOT active"
            if state == "inactive"
            else "state UNKNOWN (systemctl query failed)"
        )
        notes.append(
            f"unit {args.unit} {reason}: "
            "proceed only if you intend a recovery start (a start is a recovery, not a restart)"
        )

    for note in notes:
        print(f"NOTE: {note}", flush=True)

    if failed:
        print("FAIL: " + ", ".join(failed), flush=True)
        print(
            "REFUSING restart: fix the failed checks above, or the restart will fail closed "
            "and stop a roster that cannot come back up.",
            flush=True,
        )
        return 1

    print(
        f"PASS: roster restart preflight ok (unit={args.unit}, config={config_path})", flush=True
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
