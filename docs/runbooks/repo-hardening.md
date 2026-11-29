# Ayumi repo hardening — pre-staged vs applied

Status: **PREP ONLY** (owner go for safe prep, Owner 2026-11-29 18:27Z).
Nothing in `scripts/hardening/` has been applied. The repo stays PRIVATE.
Reference: `data/audits/ayumi-public-sweep/remediation-plan.md` §6/§8/§10,
cards 61c2592b (this) + ee6167cc.

## What is pre-staged (files in-repo, NOT applied)

| File | What it is | When it is applied |
|---|---|---|
| `scripts/hardening/protection.json` | Branch protection for `main` via `gh api repos/yozakura-ava/Ayumi/branches/main/protection -X PUT --input scripts/hardening/protection.json` | Within MINUTES of the flip to public (branch protection 403s while private on the free plan). |
| `scripts/hardening/rollback-private.sh` | Visibility PATCH back to private (`gh api repos/$repo -X PATCH -f visibility=private`), confirm-gated | The rollback leg: any unexpected post-flip finding, or if protection cannot be applied immediately after the flip. |
| `scripts/hardening/workflow-readonly.txt` | Verbatim command setting Actions default workflow permissions to read-only | Same flip-window hardening set. |
| `.github/workflows/gitleaks-history.yml` | `workflow_dispatch`-only full-history gitleaks scan (`--log-opts=--all --redact --config .gitleaks.toml`) | Triggered manually: 2x around the flip (pre-rewrite baseline, post-rewrite clean) and quarterly re-verification. |
| `.github/workflows/ci.yml` | Actions SHA-pinned: checkout `11bd71901bbe5b1630ceea73d27597364c9af683` (v4.2.2), setup-python `a26af69be951a213d495a4c3e4e4022e16d87065` (v5.6.0) | Takes effect on merge to main; no window needed. |
| `.gitleaks.toml` | Allowlist audited (blanket `tests/.*\.py` exemption DROPPED — zero current-rule hits across tests/, no recorded justification); generic account-digit + identity-class rules added (no real values in the file) | On merge. |
| `scripts/git-hooks/pre-push` | Local git pre-push hook, same pattern classes; fail-closed; gitleaks used when on PATH, grep fallback otherwise (no tool installs) | Opt-in install: `git config core.hooksPath scripts/git-hooks`. |

## Apply window sequence (owner-gated: Ava + Owner, G3)

1. Complete scrub gates (plan Phases 0–6): rewrite done, zero-hit re-verification, gitleaks-history run clean post-rewrite.
2. Flip public: `gh api repos/yozakura-ava/Ayumi -X PATCH -f visibility=public` (Ava+Owner only).
3. IMMEDIATELY apply branch protection (command above, from `protection.json`).
4. Apply workflow-readonly (command in `workflow-readonly.txt`).
5. Trigger `gitleaks-history` once more post-flip; any finding → run `scripts/hardening/rollback-private.sh` and reassess.

## Hard blocks in force until the window

No `gh api` mutation of any repo setting, no branch-protection apply, no
visibility change, no force-push, no history rewrite, no PR #12/#13 actions.
The files under `scripts/hardening/` are payloads and documentation, not
executed steps.
