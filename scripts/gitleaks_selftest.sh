#!/usr/bin/env bash
# gitleaks_selftest.sh — prove the secret-scanner rules still catch real
# leak shapes (card build/gitleaks-tune-2026-11-29).
#
# Scans synthetic content containing four leak classes and asserts each is
# reported by gitleaks. All values are fake; none may be replaced with a
# real credential, account, or identity value.
#
# Usage: GITLEAKS_BIN=/path/to/gitleaks scripts/gitleaks_selftest.sh
set -euo pipefail

GITLEAKS="${GITLEAKS_BIN:-gitleaks}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG="${REPO_ROOT}/.gitleaks.toml"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" "$REPORT"' EXIT
# Report must live OUTSIDE the scanned directory: gitleaks v8.21.2 fails to
# write it when the report path is inside --source.
REPORT="$(mktemp)"

# 1. Labeled account number (value deliberately outside the fixture
#    allowlist — any real labeled account must stay flagged).
cat > "$TMP/leak_labeled_account.py" <<'EOF'
credentials = {"account_id": 91827364}
EOF

# 2. Bare 8-digit run in a python source (bare-digits rule).
cat > "$TMP/leak_bare_digits.py" <<'EOF'
DEMO_ACCOUNT = 91827365
EOF

# 3. Generic 20+ char API key (api-key-generic rule).
cat > "$TMP/leak_api_key.py" <<'PYEOF'
API_KEY = "smoketest0000smoketest0000smoke00"
PYEOF

# 4. Personal email address (identity-class email rule; the domain is
#    chosen so no generic-domain allowlist entry suppresses it).
cat > "$TMP/leak_email.py" <<'EOF'
CONTACT = "alice@contoso.example.email"
EOF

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
for rule, fname in (("ayumi-account-bare-digits", "leak_bare_digits.py"),
                    ("api-key-generic", "leak_api_key.py"),
                    ("ayumi-email-address", "leak_email.py")):
    if (rule, fname) in seen:
        print(f"PASS  {rule} caught in {fname}")
    else:
        print(f"FAIL  {rule} NOT reported for {fname}")
        failed = True
sys.exit(1 if failed else 0)
EOF
