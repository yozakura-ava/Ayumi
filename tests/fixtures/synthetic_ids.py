"""Reserved synthetic account-id namespace for tests.

Card 62fd6b7c-194e-45a9-89f1-8aa0b7a2220b (owner-approved 2026-11-30).

WHY: the gitleaks rule ``ayumi-account-bare-digits`` correctly flags bare
7-8 digit runs, which used to force every test file that needed a fake
account id into per-line ``.gitleaksignore`` fingerprints (406 lines at
peak). Each false red cost a commit, a full CI run, and a Rin clearance
rebind. Tests must instead use the constants below.

THE NAMESPACE: every constant is a 10-character decimal string that starts
with ``'0'`` (a zero-padded digit followed by nine further digits, e.g.
``"0111111111"``). A real cTrader/FTMO account id is a decimal INTEGER and
is serialized without leading zeros, so NO real account id can ever match
the namespace pattern ``^0[0-9]{9}$``. The same strings are also exempt
from ``ayumi-account-labeled`` via an anchored allowlist entry in
``.gitleaks.toml`` (see the "synthetic namespace" block there, proven by
``scripts/gitleaks_selftest.sh``).

RULES FOR USE:
* Always import a constant; never inline the digits elsewhere.
* For code paths that require an ``int`` account id, wrap the constant:
  ``int(SYNTHETIC_ACCOUNT_A)``. Do not write the resulting 9-digit int
  literal out anywhere.
* Never store a real account id in a test, a constant here, or any
  tracked file (card b3a20b79 rule, unchanged).
* The scanner must still catch real-shaped ids everywhere, including
  under ``tests/`` — ``scripts/gitleaks_selftest.sh`` asserts both
  directions on every CI run.

Legacy mappings (kept for intent documentation; the legacy 8-digit
repeated-digit literals are intentionally NOT written anywhere so this
file stays clean of flaggable runs — see git history of the migrated
fixture files for the old values):
    legacy slot-A id -> SYNTHETIC_ACCOUNT_A (int form: int(SYNTHETIC_ACCOUNT_A))
    legacy slot-B id -> SYNTHETIC_ACCOUNT_B (int form: int(SYNTHETIC_ACCOUNT_B))
    legacy misc  id  -> SYNTHETIC_ACCOUNT_C (int form: int(SYNTHETIC_ACCOUNT_C))
"""

from __future__ import annotations

# Zero-padded (leading-zero) synthetic account ids. The leading zero is the
# namespace marker: real broker account ids are canonical integers and can
# never begin with '0'.
SYNTHETIC_ACCOUNT_A = "0111111111"
SYNTHETIC_ACCOUNT_B = "0222222222"
SYNTHETIC_ACCOUNT_C = "0999999999"

SYNTHETIC_ACCOUNT_IDS: frozenset[str] = frozenset(
    {SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C}
)


def synthetic_account_int(constant: str) -> int:
    """Return the int form of a synthetic account constant.

    ``int("0111111111") == 111111111`` (9 digits). This int is NOT part of
    the allowlisted string namespace; it is scanner-safe only because it is
    a 9-digit run (outside the bare 7-8 digit rule class) and because the
    literal is never written into tracked files — reference
    ``int(SYNTHETIC_ACCOUNT_X)`` at the use site instead.
    """
    if constant not in SYNTHETIC_ACCOUNT_IDS:
        raise ValueError(f"not a synthetic account constant: {constant!r}")
    return int(constant)
