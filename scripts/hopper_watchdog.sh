#!/bin/sh
# Hopper watchdog — keeps the canonical Ayumi hopper runner alive on ava-worker-local.
# Owner directive 2026-09-22: watchdog MUST carry a failure cap. This one aborts
# after 3 consecutive relaunches without an observed-live runner between them.
# Node has NO systemd (container) — nohup+setsid is the only launch pattern (runbook).
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$REPO/logs/hopper_watchdog.log"
CAP=3
miss=0
echo "$(date -u +%FT%TZ) watchdog started pid=$$" >> "$LOG"
while :; do
  sleep 60
  if ps aux | grep '[h]opper_runner.py' >/dev/null 2>&1; then
    miss=0
    continue
  fi
  if [ "$miss" -ge "$CAP" ]; then
    echo "$(date -u +%FT%TZ) ABORT: needs fix - $CAP relaunches without recovery; human required" >> "$LOG"
    exit 0
  fi
  miss=$((miss + 1))
  echo "$(date -u +%FT%TZ) runner dead - relaunch $miss/$CAP" >> "$LOG"
  cd "$REPO" || { echo "$(date -u +%FT%TZ) ABORT: repo missing" >> "$LOG"; exit 1; }
  nohup setsid .venv/bin/python scripts/hopper_runner.py >> "$REPO/logs/hopper_runner.out" 2>&1 &
done
