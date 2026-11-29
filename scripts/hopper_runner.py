#!/usr/bin/env python3
"""Autonomous hopper runner CLI (thin wrapper over forex_bot.hopper.runner).

CANONICAL HOME: node ava-worker-local ONLY (Owner directives 2026-11-02 + 2026-11-06:
gateway keeps brain work - do NOT run this on xeon. 2026-11-06 incident: a node-attributed
automation relaunch silently fell back to the gateway and ran there as transient
hopper-runner.service; stopped. See docs/runbooks/ava-worker-local-node.md identity gate.)

Manual detached launch (node has NO systemd - container; cron/systemd forbidden):

    cd /home/<user>/projects/Ayumi && nohup setsid .venv/bin/python scripts/hopper_runner.py >> logs/hopper_runner.out 2>&1 &

Auto-restart: scripts/hopper_watchdog.sh (Owner watchdog directive 2026-09-22) - checks
every 60s, relaunches with the pattern above, aborts after 3 consecutive failed relaunches.
Launch once alongside the runner:

    cd /home/<user>/projects/Ayumi && nohup setsid /bin/sh scripts/hopper_watchdog.sh >> logs/hopper_watchdog.log 2>&1 &

Stop cleanly (resume-safe): kill -TERM <pid>   # pid is in data/hopper-queue/state.json
Status: .venv/bin/python scripts/hopper_runner.py --status
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT / "src"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.hopper.runner import run_cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(run_cli())
