# ttc-research sources

The `extracted` and `vtt_source` entries here were dangling symlinks into
host-local /root paths (broken on every checkout, no consumers in code or
tests). Removed 2026-12-01 in card 7eb15d62: actions/setup-python cache: pip
scans the repo tree and fails with EACCES stat'ing symlinks into /root.
