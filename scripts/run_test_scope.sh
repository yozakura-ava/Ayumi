#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Card ef52ae20: AYUMI_ROOT previously crashed with "unbound variable" (set -u)
# when unset; default to the repo that carries this script.
REPO="${AYUMI_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
cd "$REPO"

usage() {
  cat <<EOF
Usage: $0 [SCOPE] [OPTIONS] [PYTEST_ARGS...]
       $0 <test_file.py...> [OPTIONS] [PYTEST_ARGS...]

Scopes (directory-scoped; REFUSED when combined with explicit *.py files):
  --unit        Run tests/unit/ (all subcategories)
  --integration Run tests/integration/ (including ctrader/)
  --strategies  Run tests/strategies/ (including ict/)
  --factory     Run tests/factory/ (SFA-1 strategy-factory contract tests)
  --e2e         Run tests/e2e/
  --regression  Run tests/regression/
  --heavy       Run only heavy-import files (numpy/pandas/scipy/sklearn)
  --full        Run all categories sequentially in separate processes

Single-file mode (card ef52ae20):
  Pass explicit *.py test files positionally WITHOUT a scope flag:
      $0 tests/unit/test_import_ctrader_bars.py
  Runs pytest on exactly those files (never the surrounding directory) with
  the standing flags -m "not live" --tb=short, under the workspace
  scripts/cpu_guard.sh fence (CPU_GUARD_AGENT, default tsubaki; override the
  guard path with CPU_GUARD_SCRIPT).

Options:
  --collect-only  Pass --collect-only to pytest (dry run)
  --live          Include tests marked @pytest.mark.live
  --help          Show this help

Remaining args after any scope are passed to pytest as extra args.
Default: excludes live tests (-m "not live")

PYTEST interpreter: a pinned pytest CONSOLE SCRIPT (card 0dc139a3,
evidence ee2932e2): TEST_SCOPE_PY_PYTEST env override (must be an
executable file) else $REPO/.venv/bin/pytest. Bare-interpreter
`python3 -m pytest` is NOT used: where the ambient python3 lacks the
venv's pytest module, `-q` runs are silent voids with the exit masked.

Hermetic-root guidance (card ce0ca25f): suites that assert on repo data/
writes can race the LIVE ayumi-cb3-collector daemon and other live
services when run from the canonical checkout (the guard exempts known
live-writer files only while their process is detected in /proc). The
owner-safe default for such suites is a git worktree root (gitignored
runtime surfaces absent there). Prefer running targeted suites from a
worktree when the collector daemon is live on this host.
EOF
}

# Parse flags
SCOPE=""
COLLECT_ONLY=""
LIVE=""
PY_FILES=()
PYTEST_EXTRA=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --unit)         SCOPE="unit"; shift ;;
    --integration)  SCOPE="integration"; shift ;;
    --strategies)   SCOPE="strategies"; shift ;;
    --factory)      SCOPE="factory"; shift ;;
    --e2e)          SCOPE="e2e"; shift ;;
    --regression)   SCOPE="regression"; shift ;;
    --heavy)        SCOPE="heavy"; shift ;;
    --full)         SCOPE="full"; shift ;;
    --collect-only) COLLECT_ONLY="--collect-only"; shift ;;
    --live)         LIVE="1"; shift ;;
    --help|-h)      usage; exit 0 ;;
    --*)            PYTEST_EXTRA+=("$1"); shift ;;
    *.py)           PY_FILES+=("$1"); shift ;;
    *)
      echo "REFUSED: '$1' is neither an option nor an explicit *.py test file." >&2
      echo "Single-file mode: pass explicit tests/**/*.py paths positionally (no scope flag)." >&2
      exit 64
      ;;
  esac
done

# Card ef52ae20 (AC2): a scope flag plus explicit files used to silently run
# the whole scope directory AND the file. Refuse loudly instead.
if [[ -n "$SCOPE" && ${#PY_FILES[@]} -gt 0 ]]; then
  echo "REFUSED: scope flags are directory-scoped and cannot be combined with explicit files." >&2
  echo "For single-file mode, pass the *.py files positionally without a scope flag." >&2
  exit 64
fi

if [[ -z "$SCOPE" && ${#PY_FILES[@]} -eq 0 ]]; then
  usage
  exit 1
fi

# Single-file mode: explicit files must exist (exit 66, like the workspace
# sibling's missing-file contract).
for f in "${PY_FILES[@]}"; do
  if [[ ! -f "$f" ]]; then
    echo "REFUSED: $REPO/$f does not exist." >&2
    exit 66
  fi
done

# Build marker filter
MARKER=()
if [[ -z "$LIVE" ]]; then
  MARKER=(-m "not live")
fi

# Card 0dc139a3 (evidence ee2932e2): pin a pytest CONSOLE SCRIPT. The
# historical bare-interpreter `python3 -m pytest` is a silent void when the
# ambient python3 does not carry the venv's pytest module (no output, exit
# masked). Resolution order:
#   1. TEST_SCOPE_PY_PYTEST (explicit override; must be an executable file)
#   2. $REPO/.venv/bin/pytest
# Otherwise fail loud. NOTE for git worktrees (they carry no .venv): set
# TEST_SCOPE_PY_PYTEST to the main checkout's .venv/bin/pytest.
resolve_pytest() {
  local candidate
  if [[ -n "${TEST_SCOPE_PY_PYTEST:-}" ]]; then
    candidate="$TEST_SCOPE_PY_PYTEST"
    if [[ ! -x "$candidate" ]]; then
      echo "REFUSED: TEST_SCOPE_PY_PYTEST='$candidate' is not an executable pytest console script." >&2
      exit 71
    fi
  elif [[ -x "$REPO/.venv/bin/pytest" ]]; then
    candidate="$REPO/.venv/bin/pytest"
  else
    echo "REFUSED: no pytest console script found (looked at \$TEST_SCOPE_PY_PYTEST and $REPO/.venv/bin/pytest)." >&2
    echo "Pin one via TEST_SCOPE_PY_PYTEST=<path>, e.g. the main checkout's .venv/bin/pytest (worktrees carry no .venv)." >&2
    exit 71
  fi
  printf '%s' "$candidate"
}
PYTEST_BIN="$(resolve_pytest)"

# Card ef52ae20: every pytest run here is fenced like the workspace siblings
# (flock + cgroup scope). Fail loud rather than run unfenced.
GUARD="${CPU_GUARD_SCRIPT:-/home/<user>/.openclaw/workspace/scripts/cpu_guard.sh}"
if [[ ! -f "$GUARD" ]]; then
  echo "REFUSED: cpu_guard.sh not found at $GUARD (set CPU_GUARD_SCRIPT)." >&2
  exit 71
fi
AGENT="${CPU_GUARD_AGENT:-tsubaki}"

# Heavy-import discovery
find_heavy() {
  grep -rlE '^\s*(import|from)\s+(numpy|pandas|scipy|sklearn)' \
    tests/unit tests/integration tests/strategies tests/e2e tests/regression \
    --include='*.py' 2>/dev/null || true
}

run_pytest() {
  local label="$1"
  shift
  local files=("$@")
  if [[ ${#files[@]} -eq 0 ]]; then
    echo "==> ${label}: no files to run"
    return 0
  fi
  echo "==> Running scope: ${label} (${#files[@]} files)"
  echo "==> pytest: ${PYTEST_BIN} (guard: ${GUARD}, agent: ${AGENT})"
  bash "$GUARD" "$AGENT" -- \
    "$PYTEST_BIN" "${MARKER[@]}" $COLLECT_ONLY --tb=short "${files[@]}" "${PYTEST_EXTRA[@]}"
}

if [[ ${#PY_FILES[@]} -gt 0 ]]; then
  run_pytest "single-file" "${PY_FILES[@]}"
  exit $?
fi

case "$SCOPE" in
  unit)
    run_pytest "unit" tests/unit/
    ;;
  integration)
    run_pytest "integration" tests/integration/
    ;;
  strategies)
    run_pytest "strategies" tests/strategies/
    ;;
  factory)
    run_pytest "factory" tests/factory/
    ;;
  e2e)
    run_pytest "e2e" tests/e2e/
    ;;
  regression)
    run_pytest "regression" tests/regression/
    ;;
  heavy)
    mapfile -t HEAVY_FILES < <(find_heavy)
    if [[ ${#HEAVY_FILES[@]} -eq 0 ]]; then
      echo "==> heavy: no heavy-import files found"
      exit 0
    fi
    run_pytest "heavy (${#HEAVY_FILES[@]} files)" "${HEAVY_FILES[@]}"
    ;;
  full)
    # Run each category in a separate process for memory isolation
    # Does NOT also run --heavy (mutually exclusive use case)
    run_pytest "unit" tests/unit/
    run_pytest "integration" tests/integration/
    run_pytest "strategies" tests/strategies/
    run_pytest "regression" tests/regression/
    # Skip e2e by default in --full unless --live is also passed
    if [[ -n "$LIVE" ]]; then
      run_pytest "e2e" tests/e2e/
    else
      echo "==> e2e: skipped (use --live to include)"
    fi
    ;;
esac
