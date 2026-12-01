# CI Runbook — secret scanning & the synthetic-ID namespace

Card 62fd6b7c-194e-45a9-89f1-8aa0b7a2220b (2026-11-30). Owner-approved.

## How secret scanning runs

- CI job `secret-scan` (`.github/workflows/ci.yml`): `gitleaks detect
  --source . --config .gitleaks.toml` — this scans the FULL git history of
  HEAD, not just the diff. Config: `.gitleaks.toml`; suppressions:
  `.gitleaksignore` (commit-independent `file:rule:line` fingerprints).
- `gitleaks-history.yml` is the same scan over `--all` refs, on-demand only.
- `scripts/gitleaks_selftest.sh` runs in CI on every push and asserts the
  rules still catch every demonstrated leak shape (including real-shaped
  account ids under `src/` AND under `tests/`) and that the documented
  exemptions (date-shaped runs, synthetic-ID namespace) still hold.

## Synthetic account ids in tests — REQUIRED namespace

Never inline a fake account id in a test. Import the reserved namespace:

```python
from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A  # (B, C too)

ACCT = int(SYNTHETIC_ACCOUNT_A)      # int contexts
payload = {"account_id": SYNTHETIC_ACCOUNT_A}  # string contexts
```

- The namespace is zero-padded 10-digit strings (`"0111111111"`, pattern
  `^0[0-9]{9}$`). Real cTrader/FTMO account ids are canonical decimal
  integers and can never carry a leading zero, so the exemption can never
  hide a real account. This is a VALUE-scoped exemption: gitleaks allowlist
  `regexes` and `paths` are independent (OR) exemptions on v8.21.2, so a
  `tests/...` path allowlist would have blinded the scanner to ALL secrets
  under tests — it was deliberately not used.
- Do NOT add per-line fingerprints to `.gitleaksignore` for synthetic
  account ids. Each fingerprint line is permanent scanner debt; the
  namespace exists so none are needed.
- `.gitleaksignore` (card 62fd6b7c): kept verbatim in its reviewed
  commit-independent `file:rule:line` form. The synthetic-ID namespace
  allowlist exempts only the NEW zero-padded constants, which never occur
  in pre-existing history, so no historical entry was prunable. An earlier
  attempt that rewrote/pruned this file un-suppressed 87 history findings
  and went red in CI; it was reverted after a controlled A/B scan of the
  identical commit range (0 leaks with the original file, 87 without).
  If CI secret-scan goes red: run the same command locally, look at the
  finding — if it is a synthetic account id, migrate to the namespace
  constants; if it is a real-shaped id, treat it as a REAL incident
  (see card 15e0c31a precedent) and never ignore it.
- Never put a real account id in any tracked file, test, or ignore entry.

## Wait-for-CI discipline (card 963c8723, 2026-12-01) — NEVER sleep-poll across turns

Builders wait for CI in one of two ways; both consume ZERO polling turns:

1. **Blocking watch (single exec call):** one call
   `gh run watch <run-id> --exit-status` — the *process* waits (up to the exec
   timeout / in background), the *model* does not burn tokens per poll.
2. **Watcher + end turn:** push, note the PR, END the turn. The host-side
   watcher (`scripts/ci/run_watcher.py`, systemd user timer
   `ayumi-ci-watcher.timer`, every 5 min) auto-merges when ALL of:
   - all PR checks concluded GREEN;
   - a clearance pair `data/build-rin-reviews/<card-uuid>-cleared.json`
     exists whose `build_sha` == PR head (canonical path read at runtime:
     `/home/ava-agent/.openclaw/workspace/data/build-rin-reviews/` — the
     directory the review lane writes pairs into);
   - the head commit body carries `DELEG-REF: <card-uuid>`.
   It merges via `gh api` with the SAME DELEG-REF trailer, receipts to
   `data/ci-watch/merge-queue.jsonl`. RED runs get their failing check node
   names appended to `data/ci-watch/red-queue.jsonl` for the next agent turn
   to classify. Ambiguous states (checks pending, missing/stale clearance,
   missing DELEG-REF, head moved) are skipped and logged to
   `data/ci-watch/watcher.log`. Kill switch: `touch data/ci-watch/DISABLED`
   makes the script exit immediately; `--dry-run` decides without merging.

Safety: watcher never force-pushes, never merges on red, never uses
`--admin`, never parses credential files, masks 6+ digit ids in logs, and
operates only on yozakura-ava/Ayumi.
