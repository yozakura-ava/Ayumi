#!/usr/bin/env bash
# Bisect harness for child B (card 7912d5e4): run a targeted subset of test
# files (polluters + the sweep_runner victim) and record pass/fail.
# Logs are written OUTSIDE the repo (/tmp) during the pytest run, because the
# conftest data-guard fails any test whose run modifies <repo>/data/ — writing
# evidence under data/ during the run would itself be pollution. The log is
# copied into data/bqes2/.../child-b/logs/ AFTER the pytest process exits.
# Usage: run_subset.sh <label> <file.py> [file.py ...]
set -uo pipefail
REPO="/home/ava-agent/projects/Ayumi/wt/14fea817"
cd "$REPO"
LABEL="$1"; shift
export CPU_GUARD_SCRIPT=/home/ava-agent/.openclaw/workspace/scripts/cpu_guard.sh
export CPU_GUARD_AGENT=tsubaki
export TEST_SCOPE_PY_PYTEST=/home/ava-agent/projects/Ayumi/.venv/bin/pytest
TMPLOG="/tmp/bqes2-child-b/${LABEL}.txt"
# NOTE: the repo .gitignore ignores any directory named "logs/", so the
# tracked evidence file name is test_<label>.txt (child A convention).
RELOG="data/bqes2/14fea817-66db-4b4d-b34b-c618aa6e5f02/child-b/test_${LABEL}.txt"
mkdir -p "$(dirname "$TMPLOG")" "$(dirname "$RELOG")"
echo "=== $LABEL :: $* ===" > "$TMPLOG"
bash scripts/run_test_scope.sh "$@" --quiet >> "$TMPLOG" 2>&1
code=$?
echo "EXIT_CODE=$code" >> "$TMPLOG"
cp "$TMPLOG" "$RELOG"
echo "--- $LABEL exit=$code ---"
grep -E "passed|failed|error" "$TMPLOG" | tail -3
exit 0
