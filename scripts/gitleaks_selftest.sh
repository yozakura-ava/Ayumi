#!/usr/bin/env bash
# gitleaks_selftest.sh — prove the secret-scanner rules still catch real
# leak shapes (card build/gitleaks-tune-2026-11-29; Rin rework 2026-11-29).
#
# Scans synthetic content containing thirteen leak classes and asserts each is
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
#   synthetic-namespace id, bare form (card 62fd6b7c)  -> DOCUMENTED EXEMPTION
#      (zero-padded 10-digit string; real ids are canonical integers and
#       cannot carry a leading zero — tests/fixtures/synthetic_ids.py)
#   synthetic-namespace id, labeled form               -> DOCUMENTED EXEMPTION
#   real-shaped account under src/                     -> caught (any rule)
#   real-shaped account under tests/                   -> caught (any rule)
#      — proves the namespace exemption did NOT blind the scanner to
#        real-shaped ids in test paths
#   current-era Discord snowflake (19 digits)         -> ayumi-discord-id
#   GitHub token                                      -> github-token
#   generic API key                                   -> api-key-generic
#   versioned API secret (v1:<32 hex>)                -> api-key-generic  (r3 M1a)
#   labeled password/token/secret >=16 chars          -> ayumi-labeled-secret-generic (r3 M1b)
#   JWT (ey hdr.payload.sig)                          -> ayumi-jwt         (r3 M1)
#   Bearer <token>                                    -> ayumi-bearer-generic (r3 M1)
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
JW_A="eyJhbGciOi"; JW_B="JIUzI1NiJ9"; JW_C="eyJzdWIiOiIxMjM0NTY3ODkwIn0"; JW_D="SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"  # jwt (fake)
BR_A="dGhpc2lzYXN5bnRoZXRpY3Rva2Vu"; BR_B="Zm9yc2VsZnRlc3Rvbmx5"      # bearer body (fake)
VS_A="v1"; VS_B="0123456789abcdef0123456789abcdef"                  # versioned api secret
PW_A="P@ssw0rd-"; PW_B="synthetic-0000"                             # labeled password
NS_PRE="0"                                                          # namespace marker (leading zero)
NS_BODY_A="111111111"; NS_BODY_B="222222222"                        # 9-digit bodies (never flagged alone)
SR_A="7412"; SR_B="8036"                                            # real-shaped account (fake, src probe)
ST_A="8502"; ST_B="6641"                                            # real-shaped account (fake, tests probe)

LAB_ACCT="${LAB_A}${LAB_B}"
REP_ACCT="${REP_A}${REP_B}"
ZP_ACCT="${ZP_A}${ZP_B}"
DATE_ACCT="${DT_A}${DT_B}${DT_C}"
SNOWFLAKE="${SN_A}${SN_B}${SN_C}${SN_D}"
# unquoted so the scanner's own labeled-secret rule (quoted-body alternate)
# does not fire on these variable-REFERENCE lines; the runtime-assembled
# VALUES still land in the probe files and must be reported there.
TOKEN=${TK_PRE}${TK_SEP}${TK_A}${TK_B}
APIKEY="${KEY_A}${KEY_B}${KEY_A}${KEY_B}${KEY_A}"
EMAIL="${EM_A}${EM_B}${EM_C}"
JWT="${JW_A}${JW_B}.${JW_C}.${JW_D}"
BEARER="${BR_A}${BR_B}"
VSECRET="${VS_A}:${VS_B}"
PASSWORD="${PW_A}${PW_B}"
NS_ID_A="${NS_PRE}${NS_BODY_A}"                                     # bare namespace id
NS_ID_B="${NS_PRE}${NS_BODY_B}"                                     # labeled namespace id
SRC_REAL="${SR_A}${SR_B}"
TESTS_REAL="${ST_A}${ST_B}"

mkdir -p "$TMP/tests" "$TMP/src"
printf '# synthetic probe (selftest)\nSYN = "%s"\n' "$NS_ID_A" > "$TMP/tests/ns_bare.py"
printf '# synthetic probe (selftest)\ncredentials = {"account_id": "%s"}\n' "$NS_ID_B" > "$TMP/tests/ns_labeled.py"
printf '# synthetic probe (selftest)\nACCOUNT = %s\n' "$SRC_REAL" > "$TMP/src/leak_real_shaped_src.py"
printf '# synthetic probe (selftest)\nACCOUNT = %s\n' "$TESTS_REAL" > "$TMP/tests/leak_real_shaped_tests.py"
printf '# synthetic probe (selftest)\ncredentials = {"account_id": "%s"}\n' "$LAB_ACCT" > "$TMP/leak_labeled_account.py"
printf '# synthetic probe (selftest)\nDEMO_ACCOUNT = %s\n' "$REP_ACCT" > "$TMP/leak_bare_repeat.py"
printf '# synthetic probe (selftest)\nDEMO_ACCOUNT = %s\n' "$ZP_ACCT" > "$TMP/leak_bare_zero_pad.py"
printf '# synthetic probe (selftest)\ncredentials = dict(account_id=%s)\n' "$DATE_ACCT" > "$TMP/leak_labeled_date.py"
printf '# synthetic probe (selftest)\nBATCH_DATE = %s\n' "$DATE_ACCT" > "$TMP/leak_bare_date.py"
printf '# synthetic probe (selftest)\nSNOWFLAKE_ID = %s\n' "$SNOWFLAKE" > "$TMP/leak_snowflake.py"
printf '# synthetic probe (selftest)\nAPI_KEY = "%s"\n' "$APIKEY" > "$TMP/leak_api_key.py"
printf '# synthetic probe (selftest)\nGITHUB_TOKEN = "%s"\n' "$TOKEN" > "$TMP/leak_github_token.py"
printf '# synthetic probe (selftest)\nCONTACT = "%s"\n' "$EMAIL" > "$TMP/leak_email.py"
printf '# synthetic probe (selftest)\nAPI_SECRET = "%s"\n' "$VSECRET" > "$TMP/leak_api_key_versioned.py"
printf '# synthetic probe (selftest)\npassword = "%s"\n' "$PASSWORD" > "$TMP/leak_password_label.py"
printf '# synthetic probe (selftest)\nAUTH = "%s"\nJWT_SAMPLE = "%s"\n' "$JWT" "$JWT" > "$TMP/leak_jwt.py"
printf '# synthetic probe (selftest)\nAUTHORIZATION = "Bearer %s"\n' "$BEARER" > "$TMP/leak_bearer.py"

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
seen_files = {os.path.basename(f["File"]) for f in findings}
failed = False
# --- synthetic namespace (card 62fd6b7c): exempt by VALUE, still scoped to
# --- the namespace shape; probes use fragment-assembled ids.
for fname, desc in (("ns_bare.py", "bare-form namespace id"),
                    ("ns_labeled.py", "labeled-form namespace id")):
    if any(f == fname for _, f in seen):
        print(f"FAIL  synthetic namespace {desc} REPORTED in {fname} — "
              "namespace exemption broke; check .gitleaks.toml allowlist")
        failed = True
    else:
        print(f"PASS  synthetic namespace {desc} exempt (not reported) in {fname}")
# --- scanner must stay sharp for real-shaped ids everywhere (HR: a loose
# --- allowlist would blind the scanner; these prove it did not).
for fname, where in (("leak_real_shaped_src.py", "src/"),
                     ("leak_real_shaped_tests.py", "tests/")):
    hit = [r for r in ("ayumi-account-labeled", "ayumi-account-bare-digits")
           if (r, fname) in seen]
    if hit:
        print(f"PASS  real-shaped account under {where} caught in {fname} ({','.join(sorted(hit))})")
    else:
        print(f"FAIL  real-shaped account under {where} NOT reported in {fname} — "
              "allowlist may be blinding the scanner")
        failed = True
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
    ("api-key-generic", "leak_api_key_versioned.py"),
    ("ayumi-labeled-secret-generic", "leak_password_label.py"),
    ("ayumi-jwt", "leak_jwt.py"),
    ("ayumi-bearer-generic", "leak_bearer.py"),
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
