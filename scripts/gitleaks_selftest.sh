#!/usr/bin/env bash
# gitleaks_selftest.sh — prove the secret-scanner rules still catch real
# leak shapes (card build/gitleaks-tune-2026-11-29; Rin rework 2026-11-29).
#
# Scans synthetic content containing nine leak classes and asserts each is
# reported by gitleaks. Every probe VALUE is assembled from small fragments
# at runtime so that NO literal in this file matches any rule — this script
# is deliberately NOT path-allowlisted, so the scanner can (and must) scan
# its own test. All values are fake; none may be replaced with a real
# credential, account, or identity value.
#
# Probe matrix (Rin's bypass probes + regressions):
#   real-shaped labeled account (NOT in fixture list) -> ayumi-account-labeled
#   repeated-digit 8-digit account                    -> ayumi-account-bare-digits
#   zero-padded account                               -> ayumi-account-bare-digits
#   labeled date-shaped account (e.g. 2025-06-17)     -> ayumi-account-labeled
#   bare date-shaped 8-digit run                      -> DOCUMENTED EXEMPTION
#      (not reported; see .gitleaks.toml allowlist comment — 49 tree hits
#       exceed the 40-fingerprint budget, so the date regex is kept)
#   current-era Discord snowflake (19 digits)         -> ayumi-discord-id
#   GitHub token                                      -> github-token
#   generic API key                                   -> api-key-generic
#   personal email                                    -> ayumi-email-address
#
# Usage: GITLEAKS_BIN=/path/to/gitleaks scripts/gitleaks_selftest.sh
set -euo pipefail

GITLEAKS="${GITLEAKS_BIN:-gitleaks}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG="${REPO_ROOT}/.gitleaks.toml"

TMP="$(mktemp -d)"
REPORT="$(mktemp)"
trap 'rm -rf "$TMP" "$REPORT"' EXIT
# Report must live OUTSIDE the scanned directory: gitleaks v8.21.2 fails to
# write it when the report path is inside --source.

# --- Probe values, assembled from fragments. Each fragment is too short or
# --- too irregular to match any rule on its own.
LAB_A="6304";   LAB_B="4217"                     # labeled account (fake)
REP_A="8888";   REP_B="8888"                     # repeated digits
ZP_A="1000";    ZP_B="0000"                      # zero-padded account
DT_A="2025"; DT_B="06"; DT_C="17"                # date-shaped 8 digits
SN_A="158765";  SN_B="432109"; SN_C="876543"; SN_D="2"   # snowflake (fake)
TK_PRE="ghp";    TK_SEP="_"                       # token prefix
TK_A="abcdefghijklmnopqrstuvwxyz"; TK_B="0123456789"        # token body
KEY_A="smoketest"; KEY_B="0000"; KEY_C="zz"     # api-key body
EM_A="alice";   EM_B="@contoso."; EM_C="example.email"      # email

LAB_ACCT="${LAB_A}${LAB_B}"
REP_ACCT="${REP_A}${REP_B}"
ZP_ACCT="${ZP_A}${ZP_B}"
DATE_ACCT="${DT_A}${DT_B}${DT_C}"
SNOWFLAKE="${SN_A}${SN_B}${SN_C}${SN_D}"
TOKEN="${TK_PRE}${TK_SEP}${TK_A}${TK_B}"
APIKEY="${KEY_A}${KEY_B}${KEY_A}${KEY_B}${KEY_A}"
EMAIL="${EM_A}${EM_B}${EM_C}"

printf '# synthetic probe (selftest)\ncredentials = {"account_id": "%s"}\n' "$LAB_ACCT" > "$TMP/leak_labeled_account.py"
printf '# synthetic probe (selftest)\nDEMO_ACCOUNT = %s\n' "$REP_ACCT" > "$TMP/leak_bare_repeat.py"
printf '# synthetic probe (selftest)\nDEMO_ACCOUNT = %s\n' "$ZP_ACCT" > "$TMP/leak_bare_zero_pad.py"
printf '# synthetic probe (selftest)\ncredentials = dict(account_id=%s)\n' "$DATE_ACCT" > "$TMP/leak_labeled_date.py"
printf '# synthetic probe (selftest)\nBATCH_DATE = %s\n' "$DATE_ACCT" > "$TMP/leak_bare_date.py"
printf '# synthetic probe (selftest)\nSNOWFLAKE_ID = %s\n' "$SNOWFLAKE" > "$TMP/leak_snowflake.py"
printf '# synthetic probe (selftest)\nAPI_KEY = "%s"\n' "$APIKEY" > "$TMP/leak_api_key.py"
printf '# synthetic probe (selftest)\nGITHUB_TOKEN = "%s"\n' "$TOKEN" > "$TMP/leak_github_token.py"
printf '# synthetic probe (selftest)\nCONTACT = "%s"\n' "$EMAIL" > "$TMP/leak_email.py"

"$GITLEAKS" detect --no-git --source "$TMP" --config "$CONFIG" \
  --report-format json --report-path "$REPORT" >/dev/null 2>&1 || true

python3 - "$REPORT" <<'EOF'
import json, os, sys
try:
    findings = json.load(open(sys.argv[1]))
except Exception:
    findings = []
# --no-git mode emits absolute paths; compare on basenames.
seen = {(f["RuleID"], os.path.basename(f["File"])) for f in findings}
failed = False
# The labeled-account line may be reported by the labeled rule, the bare
# digit rule, or both; any of those proves the scanner caught it.
caught = [r for r in ("ayumi-account-labeled", "ayumi-account-bare-digits")
          if (r, "leak_labeled_account.py") in seen]
if caught:
    print(f"PASS  labeled account caught in leak_labeled_account.py ({','.join(sorted(caught))})")
else:
    print("FAIL  labeled account NOT reported for leak_labeled_account.py")
    failed = True
cdate = [r for r in ("ayumi-account-labeled", "ayumi-account-bare-digits")
         if (r, "leak_labeled_date.py") in seen]
if cdate:
    print(f"PASS  labeled date-shaped account caught in leak_labeled_date.py ({','.join(sorted(cdate))})")
else:
    print("FAIL  labeled date-shaped account NOT reported for leak_labeled_date.py")
    failed = True
# Bare date-shaped 8-digit runs are exempt by documented allowlist entry
# (see .gitleaks.toml); assert the exemption still holds — if this ever
# becomes REPORTED, the allowlist comment and header must be updated.
if any(r == "ayumi-account-bare-digits" for r, f in seen if f == "leak_bare_date.py"):
    print("FAIL  bare date-shaped run REPORTED for leak_bare_date.py — "
          "documented exemption no longer holds; update .gitleaks.toml comment")
    failed = True
else:
    print("PASS  bare date-shaped run exempt (not reported) in leak_bare_date.py")
checks = [
    ("ayumi-account-bare-digits", "leak_bare_repeat.py"),
    ("ayumi-account-bare-digits", "leak_bare_zero_pad.py"),
    ("ayumi-discord-id", "leak_snowflake.py"),
    ("github-token", "leak_github_token.py"),
    ("api-key-generic", "leak_api_key.py"),
    ("ayumi-email-address", "leak_email.py"),
]
for rule, fname in checks:
    if (rule, fname) in seen:
        print(f"PASS  {rule} caught in {fname}")
    else:
        print(f"FAIL  {rule} NOT reported for {fname}")
        failed = True
sys.exit(1 if failed else 0)
EOF
