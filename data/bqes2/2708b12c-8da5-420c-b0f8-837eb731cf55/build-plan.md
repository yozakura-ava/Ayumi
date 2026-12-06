# Build plan — card 2708b12c placeholder sweep (phase 6)

Branch: `autodev/2708b12c-placeholders`, base `9288ef14` (= origin/main).
SP estimate at open: ~0.5 (mechanical literal sweep, 20 files, 27 hits).

## Approach
Follow each file's own path-resolution pattern:
- In-repo defaults → `Path(__file__)`-derived roots (`PROJECT_ROOT`, `REPO`, `ROOT`), matching neighbouring code.
- Cross-checkout / host-path defaults → `Path.home()` (matches `ctrader_broker/config.py` DEFAULT_BROKER_ROOT) or `${HOME}` in shell.
- Shell script dirs → `dirname "$0"`-derived repo root (hopper_watchdog.sh).
- Prose-only hits (docstrings/comments) → reworded to `$HOME/projects/Ayumi`, `<repo-root>`, `<home>`, or generic "placeholder" phrasing; no code change.
- No new env vars added; existing overrides (`AYUMI_BROKER_ROOT`, `AYUMI_ROOT`, `CPU_GUARD_SCRIPT`, `SOCKET_ENV`) preserved.
- ctrader_credential_probe.py's `"<user>" in str(socket_path)` sanitized-lineage guard left untouched (functional code).

## Gate
`grep -rn --binary-files=without-match "/home/<user>" scripts/ src/forex_bot/ --exclude-dir=__pycache__ | wc -l` → 0 at tip.

## Verification
- py_compile: 17 touched .py files, all rc=0.
- bash -n: hopper_watchdog.sh, run_tournament_capped.sh, run_test_scope.sh, all rc=0.
- Targeted tests via `bash scripts/run_test_scope.sh <file>` (see test-results.txt).

## Files touched
See `hits_before.txt`, `hits_after.txt`, `parity.txt` in this directory.
