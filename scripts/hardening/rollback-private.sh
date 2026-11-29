#!/usr/bin/env bash
# ROLLBACK — visibility PATCH back to private.
# PRE-STAGED ONLY — apply-only-during-flip-window (or any post-flip incident).
# This is the rollback leg of the make-public window (remediation plan §8):
# if anything unexpected appears post-flip, flip back to private within minutes.
# Owner go required (Ava+Owner, G3); this script mutates a repo setting via
# gh api and must NEVER be run outside the approved window.
set -euo pipefail

repo="${1:-yozakura-ava/Ayumi}"

echo "Rolling back $repo to PRIVATE. This is a destructive-to-publicity repo setting change."
printf 'Type the repo name to confirm: '
read -r confirm
if [ "$confirm" != "$repo" ]; then
  echo "Confirmation mismatch — aborting." >&2
  exit 1
fi

gh api "repos/$repo" -X PATCH -f visibility=private
echo "Done: $repo is private again. Follow docs/runbooks/repo-hardening.md for post-rollback steps."
