#!/usr/bin/env bash
# Ayumi tournament capped local execution wrapper — card 980a0289.
#
# Runs scripts/run_tournament.py INSIDE the user-level cap slice
# `ayumi-tournament.slice` (Owner envelope 2026-11-16: <=8 of 16 cores
# via CPUQuota=800%, MemoryMax=16G, MemorySwapMax=0).  Refuses — loudly,
# with a non-zero exit — to start anything unless the slice is active,
# so a tournament can never escape the envelope by accident.
#
# Layout (primary-host runtime, see docs/runbooks/tournament-and-strategy-testing.md):
#   /home/<user>/projects/ayumi-tournament/ayumi      fresh clone of canonical main
#   /home/<user>/projects/ayumi-tournament/venv-cpu   CPU venv (this wrapper's default interpreter)
#   /home/<user>/projects/ayumi-tournament/data/…     tournament-local DuckDB (AYUMI_DUCKDB_PATH)
#
# Environment overrides:
#   AYUMI_TOURNAMENT_SLICE   slice unit name          (default ayumi-tournament.slice)
#   AYUMI_TOURNAMENT_VENV    venv bin dir             (default <repo>/../venv-cpu/bin)
#   AYUMI_DUCKDB_PATH        passed through to the runner (tournament-local DB; never the
#                            live engine DB — ayumi-engine holds its write lock under soak)
#
# Usage:
#   scripts/run_tournament_capped.sh --symbol XAUUSD --timeframe H1 \
#       --window 2024-05-01:2024-07-01 --strategies srmr_plus
#   scripts/run_tournament_capped.sh --print-command --symbol XAUUSD   # dry-run: print argv only
#
# The wrapper prints `AYUMI_TOURNAMENT_SCOPE=<unit>` before exec so proof
# harnesses can locate the scope's cgroup for limits readback.
#
# DB persistence (card 6f56c63e): transient runs have no unit-file
# EnvironmentFile, so the runner never saw AYUMI_DATABASE_URL and
# stats_persistence stayed un-wired.  This wrapper now assembles the DSN
# from the canonical checkout's .env discrete AYUMI_PG* vars (anchored
# like ayumi-demo-roster.service does with AYUMI_BROKER_ROOT) and exports
# AYUMI_DATABASE_URL so the systemd-run --scope inherits it.  Resolution
# order:
#   1. $AYUMI_DATABASE_URL already set in the caller env -> passed through
#      untouched (no override).
#   2. $AYUMI_DISABLE_DB_PERSIST=1 -> documented explicit opt-out; the var
#      is left unset and stats_persistence skips persistence (its contract).
#   3. canonical .env AYUMI_PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD ->
#      assembled into a postgres:// URL (password URL-quoted).  Any missing
#      piece is a fail-loud exit 2.  The DSN is NEVER echoed or logged.
# No secret values live in any committed file (RULE #2 class).

set -euo pipefail

SLICE_NAME="${AYUMI_TOURNAMENT_SLICE:-ayumi-tournament.slice}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_BIN="${AYUMI_TOURNAMENT_VENV:-${REPO_ROOT}/../venv-cpu/bin}"
PYBIN="${VENV_BIN}/python"
# Canonical checkout anchoring the live .env (AYUMI_BROKER_ROOT pattern,
# card 6f56c63e).  The runtime clone has no .env of its own.
BROKER_ROOT="${AYUMI_BROKER_ROOT:-/home/<user>/projects/Ayumi}"
ENV_FILE="${BROKER_ROOT}/.env"

die() {
    echo "run_tournament_capped: REFUSING — $*" >&2
    exit 2
}

# --print-dsn-source: second dry run (card 6f56c63e AC2).  Prints the
# resolution outcome WITHOUT the DSN value: source label + env file path.
# Used by tests and proof harnesses to prove env inheritance wiring.
resolve_dsn_source() {
    if [[ -n "${AYUMI_DATABASE_URL:-}" ]]; then
        echo "DSN_SOURCE=caller_env"
    elif [[ "${AYUMI_DISABLE_DB_PERSIST:-}" == "1" ]]; then
        echo "DSN_SOURCE=disabled_optout"
    elif [[ -f "${ENV_FILE}" ]] && grep -q '^AYUMI_PGHOST=' "${ENV_FILE}" \
        && grep -q '^AYUMI_PGDATABASE=' "${ENV_FILE}" \
        && grep -q '^AYUMI_PGUSER=' "${ENV_FILE}" \
        && grep -q '^AYUMI_PGPASSWORD=' "${ENV_FILE}"; then
        echo "DSN_SOURCE=canonical_env (${ENV_FILE})"
    else
        echo "DSN_SOURCE=NONE"
    fi
}

if [[ "${1:-}" == "--print-dsn-source" ]]; then
    resolve_dsn_source
    exit 0
fi

# --print-command: dry run. Print the exact argv (one per line) without
# executing anything or touching systemd. Used by tests and proof harnesses.
if [[ "${1:-}" == "--print-command" ]]; then
    shift
    printf '%s\n' \
        systemd-run --user --scope \
        "--slice=${SLICE_NAME}" \
        --unit='ayumi-tournament-run-<timestamp>-<pid>' \
        "${PYBIN}" \
        "${REPO_ROOT}/scripts/run_tournament.py" \
        "$@"
    exit 0
fi

# Precondition 1: interpreter must exist (fail before anything else).
if [[ ! -x "${PYBIN}" ]]; then
    die "tournament venv python not found or not executable: ${PYBIN}
  create the CPU venv first:  python3 -m venv --upgrade-deps ${REPO_ROOT}/../venv-cpu
  or override the location:   AYUMI_TOURNAMENT_VENV=/path/to/venv/bin"
fi

# Precondition 2 (card-mandated fail-loud guard): the cap slice must be
# active. No active slice = no envelope = no tournament. This must also
# fire when systemctl / the user bus is unavailable (CI, containers).
if ! command -v systemctl >/dev/null 2>&1; then
    die "systemctl is not available on this host — cannot verify cap slice '${SLICE_NAME}'. Tournaments run only inside the cap slice (card 980a0289)."
fi
if ! systemctl --user is-active --quiet "${SLICE_NAME}"; then
    die "cap slice '${SLICE_NAME}' is not active — refusing to start an uncapped tournament.
  start it:            systemctl --user start ${SLICE_NAME}
  inspect limits:      systemctl --user show ${SLICE_NAME} -p CPUQuotaPerSecUSec -p MemoryMax -p MemorySwapMax
  unit file:           ~/.config/systemd/user/${SLICE_NAME} (see docs/runbooks/tournament-and-strategy-testing.md)"
fi

# Card 6f56c63e: wire AYUMI_DATABASE_URL into the transient scope so
# stats_persistence reaches the canonical TimescaleDB store.  Caller-set
# wins; explicit opt-out honored; otherwise assemble from canonical .env
# discrete vars (fail loud).  The assembled DSN is never printed.
wire_database_url() {
    if [[ -n "${AYUMI_DATABASE_URL:-}" ]]; then
        echo "DB persistence: using caller-provided AYUMI_DATABASE_URL"
        return 0
    fi
    if [[ "${AYUMI_DISABLE_DB_PERSIST:-}" == "1" ]]; then
        echo "DB persistence: AYUMI_DISABLE_DB_PERSIST=1 — persistence explicitly off (stats_persistence contract)"
        return 0
    fi
    [[ -r "${ENV_FILE}" ]] || die "canonical .env not readable: ${ENV_FILE}
  tournament scorecards must persist to the canonical store (card 6f56c63e);
  set AYUMI_DATABASE_URL, AYUMI_BROKER_ROOT to the canonical checkout, or
  AYUMI_DISABLE_DB_PERSIST=1 to opt out explicitly"
    local pg_host pg_port pg_db pg_user pg_pass
    pg_host="$(grep -E '^AYUMI_PGHOST=' "${ENV_FILE}" | head -1 | cut -d= -f2-)"
    pg_port="$(grep -E '^AYUMI_PGPORT=' "${ENV_FILE}" | head -1 | cut -d= -f2-)"
    pg_db="$(grep -E '^AYUMI_PGDATABASE=' "${ENV_FILE}" | head -1 | cut -d= -f2-)"
    pg_user="$(grep -E '^AYUMI_PGUSER=' "${ENV_FILE}" | head -1 | cut -d= -f2-)"
    pg_pass="$(grep -E '^AYUMI_PGPASSWORD=' "${ENV_FILE}" | head -1 | cut -d= -f2-)"
    [[ -n "${pg_host}" && -n "${pg_db}" && -n "${pg_user}" && -n "${pg_pass}" ]] \
        || die "canonical .env lacks AYUMI_PGHOST/PGDATABASE/PGUSER/PGPASSWORD — cannot wire AYUMI_DATABASE_URL (card 6f56c63e fail-loud)"
    pg_port="${pg_port:-5432}"
    # URL-quote the password via python (stdlib urllib); value never echoed.
    local quoted_pass
    quoted_pass="$("${PYBIN}" -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "${pg_pass}")" \
        || die "could not URL-encode DB password"
    export AYUMI_DATABASE_URL="postgresql://${pg_user}:${quoted_pass}@${pg_host}:${pg_port}/${pg_db}"
    echo "DB persistence: AYUMI_DATABASE_URL wired from ${ENV_FILE} (value withheld)"
}
wire_database_url

SCOPE_UNIT="ayumi-tournament-run-$(date +%s)-$$"
echo "AYUMI_TOURNAMENT_SCOPE=${SCOPE_UNIT}.scope"
echo "AYUMI_TOURNAMENT_SLICE=${SLICE_NAME}"
exec systemd-run --user --scope "--slice=${SLICE_NAME}" --unit="${SCOPE_UNIT}" \
    "${PYBIN}" "${REPO_ROOT}/scripts/run_tournament.py" "$@"
