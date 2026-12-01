#!/usr/bin/env python3
"""Daily cTrader credential health probe — hardened (card 837a409e).

VERDICT CONTRACT (card 837a409e, owner ruling 2026-11-13)
  Local-only checks — credential presence, access-token expiry math,
  refresh-token presence, OAuth-endpoint HTTPS reachability — are
  UNVERIFIED-LOCAL. They are labeled ``unverified-local`` in the JSONL
  record and can only ever produce FAILURE verdicts. Exit 0 requires a
  REAL authenticated round-trip: ``ProtoOAApplicationAuth`` against the
  cTrader protobuf endpoint, sent through the proven in-repo transport
  primitives (``data/ctrader_client.py``: same Client/TcpProtocol,
  payloadType-routed error extraction, and one-shot reactor runner the
  historical client uses — no new auth transport is written here).

  App auth validates the OAuth application credentials on the live
  endpoint without consuming the single (app_id, account_id) session
  slot, so it is safe to run while a forward test holds that slot.

TOKEN LIFECYCLE (Oct-4 burn rule — binding)
  The ONLY refresh path is ``TokenLifecycle.force_refresh()`` from
  ``src/forex_bot/adapters/ctrader/token_lifecycle.py``, backed by the
  canonical-backed ``CredentialStore`` — the same wiring the forward test
  engine uses. A forced refresh persists the rotated pair DIRECTLY to
  ``data/.credentials`` (atomic write; ``last_refreshed`` stamped as the
  rotation evidence; the server-issued TTL stored as ``expires_at``).
  An ad-hoc OAuth refresh call is NEVER made: refresh tokens rotate,
  and a refresh whose rotation is not persisted burns the grant
  (verified 2026-10-04; recovery requires owner portal re-auth).

STORE DRIFT CHECK (RULE #2 — card a5f8db22, Owner 2026-11-17 inversion)
  There is ONE credential source of truth: ``data/.credentials``. The
  former ``.env`` synced mirror is GONE, so there is nothing to
  reconcile; the drift detector is INVERTED — legacy ``CTRADER_OPENAPI_*``
  entries in ``.env`` are a LOUD anomaly (``legacy_env_entries`` status,
  an ERROR in the log/record, refresh refused, exit 2), never a sync
  source, and no store is ever written by the drift check.
  ``migrate_from_env()`` remains a LEGACY FALLBACK ONLY, used by
  ``_build_auth`` when the canonical store is missing entirely (fresh
  checkout bootstrap); that migration removes the .env entries by
  construction. The probe loads credentials from the canonical JSON store
  and does NOT call ``CTraderAuth.create()``: that factory only LOGS
  startup_check's dual-source error while still constructing; the probe
  reports the anomaly itself through the inverted drift check after the
  full check ladder.

CHECKS
  1. Credential load (data/.credentials via CTraderAuth)            [local]
  2. Access token status / expiry math (TokenManager validation)    [local]
  3. Refresh token presence                                         [local]
  4. OAuth endpoint HTTPS reachability                              [local]
  5. Store drift check (.env legacy entries = LOUD anomaly)         [keeper]
  6. TokenLifecycle.force_refresh() when expires_at absent/near     [keeper]
  7. Verified auth via broker ``auth-check`` IPC (CB2)              [verdict]

EXIT CODES
  0 = verified_auth_ok / verified_auth_ok_refreshed — VERIFIED auth passed
      via the connection broker (CB2, card d7776922: the auth evidence is
      the broker's ``auth-check`` IPC round-trip on THE owned session; this
      probe NEVER opens its own cTrader transport) and the near-expiry
      refresh, when triggered, succeeded
  1 = degraded — verified auth, but a needed refresh was skipped
      (--no-refresh)
  2 = broken — credentials missing/placeholder, legacy .env CTRADER_*
      entries present (dual-source anomaly), the refresh grant was
      rejected, or the authenticated round-trip failed

SCHEDULING (primary-host, card 837a409e)
  The original cron example below was never installed (2026-11-13 audit:
  the probe reported "healthy" while the grant was dead because nothing
  re-checked it). ``crontab`` is unusable for the <user> user on
  primary-host (setgid stripped by no_new_privs: mkstemp/fopen Permission
  denied), so the daily 06:00 UTC schedule runs as a systemd --user
  timer (units: data/bqes2/837a409e-*/ayumi-credential-probe.{service,timer},
  installed under ~/.config/systemd/user/). Equivalent crontab line,
  for documentation and any future host where crontab works:

    0 6 * * * cd /home/<user>/projects/Ayumi && .venv/bin/python3 scripts/ctrader_credential_probe.py >> data/ops/ctrader_credential_probe.log 2>&1
"""  # noqa: E501

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import socket
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

# Allow running from repo root without package install
project_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(project_root / "src" / "forex_bot"))

from adapters.ctrader.auth import CTraderAuth
from adapters.ctrader.credentials import CredentialError, CredentialManager
from adapters.ctrader.credential_store import TOKEN_TTL, CredentialStore
from adapters.ctrader.token_lifecycle import (
    REFRESH_BUFFER,
    TokenLifecycle,
    TokenRefreshError,
)
from adapters.ctrader.token_manager import TokenManager, TokenStatus

logger = logging.getLogger("ctrader_credential_probe")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

OUTPUT_PATH = project_root / "data" / "ops" / "ctrader_credential_health.jsonl"
CTRADER_OAUTH_REFRESH_URL = "https://openapi.ctrader.com/apps/token"
ENV_PATH = project_root / ".env"
CREDENTIALS_JSON_PATH = project_root / "data" / ".credentials"
TOKEN_STATE_PATH = project_root / "data" / "token_state.json"
# C1 (card a5f8db22): cTrader OAuth access-token TTL — re-exported from the
# credential store layer, which derives canonical expiry from rotation
# evidence (last_refreshed) + TOKEN_TTL, never probe/write time. A real
# refresh supersedes this with the server-issued TTL via TokenLifecycle.
_PROTOBUF_PORT = 5035

# Local copy of placeholder values to avoid depending on private TokenManager internals
_PLACEHOLDER_VALUES = {
    "",
    "none",
    "null",
    "todo",
    "changeme",
    "***",
    "new-access",
    "new-refresh",
}



def _write_health_record(record: dict) -> None:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, default=str) + "\n")


def _api_reachable(url: str = CTRADER_OAUTH_REFRESH_URL, timeout: float = 10.0) -> tuple[bool, str]:
    """Lightweight HTTPS reachability check; no credentials sent."""
    parsed = urlparse(url)
    host = parsed.hostname or "openapi.ctrader.com"
    port = parsed.port or 443
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as ssock:
                ssock.settimeout(timeout)
                ssock.sendall(
                    f"HEAD {parsed.path or '/'} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("utf-8")
                )
                response = ssock.recv(1024).decode("utf-8", errors="ignore")
        if "HTTP/1.1" in response or "HTTP/2" in response or "400" in response:
            return True, f"API reachable at {host}:{port}"
        return False, f"Unexpected response from {host}:{port}: {response[:120]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"API unreachable at {host}:{port}: {exc}"


def _overall_status(checks: dict) -> tuple[int, str]:
    """Derive exit code and summary from LOCAL-only checks.

    Local-only ladder, kept for backward compatibility with the original
    probe contract (and tests/unit/test_ctrader_scripts.py). It can only
    produce failure/degraded verdicts; the probe's exit code comes from
    :func:`_final_verdict`, which additionally requires the authenticated
    round-trip to pass before exit 0.
    """
    if not checks["credentials_loaded"]:
        return 2, "credentials_not_loaded"
    if checks["token_status"] in (TokenStatus.MISSING, TokenStatus.PLACEHOLDER):
        return 2, "access_token_missing_or_placeholder"
    if not checks["api_reachable"]:
        return 2, "api_unreachable"
    if checks["refresh_status"] == "missing_or_placeholder":
        return 2, "refresh_token_missing_or_placeholder"
    if checks["token_status"] == TokenStatus.EXPIRED:
        return 2, "access_token_expired"
    if checks["token_status"] == TokenStatus.CRITICAL:
        return 2, "access_token_critical"
    if checks["token_status"] == TokenStatus.WARNING:
        return 1, "access_token_near_expiry"
    return 0, "healthy"


# ── Keeper: store drift check (RULE #2 inversion — card a5f8db22) ────────


def _reconcile_stores(cred_mgr: CredentialManager, env_path: Path, cred_path: Path) -> dict:
    """Single-source drift check: legacy .env CTRADER_* entries = LOUD anomaly.

    RULE #2 (card a5f8db22, Owner 2026-11-17 inversion): there is ONE
    credential source — ``data/.credentials``. The former ``.env`` synced
    mirror is gone, so there is nothing to reconcile; legacy
    ``CTRADER_OPENAPI_*`` entries in ``.env`` are an ERROR (reported here,
    refreshed refusal + exit-2 verdict in the caller), never a sync
    source, and no store is ever written by this check.

    Returns a report dict with key NAMES and fingerprints only — never
    credential values.
    """
    report: dict = {
        "env_ctrader_keys": [],
        "credentials_refresh_fingerprint": None,
        "status": "skipped",
    }
    try:
        cred_data = cred_mgr.load()
        report["credentials_refresh_fingerprint"] = _fingerprint(cred_data.get("refresh_token"))
    except Exception as exc:  # noqa: BLE001
        report["status"] = "credentials_store_unreadable"
        report["error"] = str(exc)[:200]
        return report

    legacy_keys = cred_mgr.legacy_env_keys()
    report["env_ctrader_keys"] = legacy_keys
    if legacy_keys:
        report["status"] = "legacy_env_entries"
        logger.error(
            "Legacy CTRADER_* entries present in %s (%s) — data/.credentials is "
            "the single credential source (RULE #2, card a5f8db22); remove the "
            ".env entries",
            env_path,
            ", ".join(legacy_keys),
        )
        return report

    report["status"] = "env_clean"
    return report


def _build_auth(env_path: Path, cred_path: Path, token_state_path: Path):
    """Load credentials from the CANONICAL JSON store (RULE #2 — card a5f8db22).

    Deliberately does NOT use ``CTraderAuth.create()``: that factory only
    LOGS CredentialManager.startup_check()'s dual-source error while still
    constructing; this probe reports the anomaly itself — loudly, with an
    exit-2 verdict — through :func:`_reconcile_stores`' inverted drift
    check after the full check ladder.

    Falls back to the legacy ``migrate_from_env()`` design when the JSON
    store is missing entirely (fresh-checkout bootstrap); that migration
    removes the .env entries by construction (RULE #2). Returns
    ``(auth, cred_mgr)``.
    """
    cred_mgr = CredentialManager(credentials_path=cred_path, env_path=env_path)
    try:
        credentials = cred_mgr.load()
    except CredentialError:
        if not cred_mgr.needs_migration():
            raise
        credentials = cred_mgr.migrate_from_env()
        logger.info("Canonical store missing — migrated credentials from .env to %s", cred_path)
    token_mgr = TokenManager(token_path=str(token_state_path), env_path=str(env_path))
    # CTraderAuth is normally built via .create(); direct composition here
    # skips only the false-positive startup_check (see docstring).
    auth = CTraderAuth(cred_mgr, token_mgr, credentials)
    return auth, cred_mgr


def _fingerprint(value: str | None) -> str:
    """Short sha256 prefix of a credential value — never the value itself."""
    if not value:
        return "absent"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _needs_refresh(expires_at: datetime | None, now: datetime, buffer: timedelta | None = None) -> bool:
    """True when ``expires_at`` is absent/unparseable or within ``buffer``.

    ``expires_at is None`` is the manual-token case (no rotation evidence
    at all): TokenLifecycle's ``ensure_valid`` would skip such a token
    forever, so the keeper treats absent expiry as refresh-due and lets
    the OAuth grant — the validity oracle — issue a fresh pair with a
    real server TTL. Canonical mode derives expiry from the store
    (stored ``expires_at``, else ``last_refreshed`` + TOKEN_TTL), so
    None now means "no evidence whatsoever".
    """
    buffer = buffer or REFRESH_BUFFER
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return (expires_at - now) <= buffer


def _refresh_gate(env_store: CredentialStore, *, refresh_enabled: bool, now: datetime) -> dict:
    """Refresh via TokenLifecycle.force_refresh() when expiry is absent/near.

    RULE #2: ``env_store`` is the canonical-backed CredentialStore — a
    forced refresh persists the rotated pair DIRECTLY to
    ``data/.credentials`` (atomic write; ``last_refreshed`` stamped as
    rotation evidence; the server-issued TTL stored as ``expires_at``).
    The former .env mirror step is gone: one store, written by its own
    sanctioned writer. No ad-hoc OAuth call is ever issued (Oct-4 burn
    rule).
    """
    gate: dict = {
        "needed": False,
        "action": "not_attempted",
        "message": "",
        "mirror_status": "not_applicable_single_store",
    }
    try:
        creds = env_store.load()
    except Exception as exc:  # noqa: BLE001
        gate.update({"action": "failed", "message": f"credential store unreadable: {exc}"[:200]})
        return gate

    gate["needed"] = _needs_refresh(creds.expires_at, now)
    if not gate["needed"]:
        gate["action"] = "not_needed"
        expires_at = creds.expires_at
        remaining_days = (expires_at - now).total_seconds() / 86400
        gate["message"] = (
            f"expires_at={expires_at.isoformat()}; {remaining_days:.1f}d remaining "
            f"> {REFRESH_BUFFER.days}d buffer — refresh skipped (C1 gate)"
        )
        return gate

    if not refresh_enabled:
        gate["action"] = "skipped_no_refresh_flag"
        gate["message"] = "refresh needed but --no-refresh set (local-only mode)"
        return gate

    lifecycle = TokenLifecycle(env_store)
    try:
        lifecycle.force_refresh()
    except TokenRefreshError as exc:
        gate["action"] = "forced_refresh_failed"
        gate["message"] = f"TokenRefreshError (retry={exc.retry}): {exc}"[:300]
        return gate
    except Exception as exc:  # noqa: BLE001
        gate["action"] = "forced_refresh_failed"
        gate["message"] = f"unexpected refresh error: {exc}"[:300]
        return gate

    gate["action"] = "forced_refresh_ok"
    fresh = env_store.load()
    gate["message"] = (
        f"refreshed via TokenLifecycle.force_refresh; expires_at="
        f"{fresh.expires_at.isoformat() if fresh.expires_at else 'unknown'}"
    )
    return gate


# ── Verified authentication via the connection broker (CB2, card d7776922) ─


def _verified_auth_via_broker(sender=None) -> tuple[bool, str]:
    """Verified authentication evidence VIA THE BROKER (CB2 migration).

    The probe no longer performs its own ProtoOAApplicationAuth transport:
    RULE #1 (ONE cTrader connection server-wide) forbids consumer-side
    cTrader connections. The broker's ``auth-check`` IPC method answers
    from THE owned session — a real app-auth round-trip when the adapter
    supports it, else the session's AUTHENTICATED chain state with an
    explicit ``mode`` label so the evidence class is never ambiguous.

    ``sender`` is injectable for unit tests (default: BrokerClient).
    Broker down → FAIL (fail-closed; verdict 2). Messages never carry
    credential material.

    The OAuth-endpoint HTTPS reachability check (check 4) remains
    broker-independent on purpose: it probes
    https://openapi.ctrader.com (plain HTTPS, no cTrader session slot)
    and stays a local-only signal.
    """
    if sender is None:
        from ctrader_broker import BrokerClient
        from ctrader_broker.config import default_socket_path

        socket_path = default_socket_path()
        # Sanitized-lineage guard (card 19c0e511): some checkouts/commits
        # carry a literal ``/home/<user>/`` placeholder default (fresh-history
        # sanitization, e.g. 984c731e). The probe always talks to the broker
        # of ITS OWN project root, never a templated path — but still via
        # broker IPC only (RULE #1: no direct cTrader connection).
        if "<user>" in str(socket_path):
            socket_path = project_root / "data" / "ctrader-broker.sock"
        client = BrokerClient(socket_path=socket_path)

        def sender():
            return client.request("auth-check")

    try:
        result = sender()
    except Exception as exc:  # noqa: BLE001 — envelope everything loudly
        return False, (
            f"broker auth-check failed (broker down or refused — fail-closed, "
            f"no direct-connect fallback): {exc}"
        )[:300]
    if not isinstance(result, dict) or result.get("authenticated") is not True:
        return False, f"broker auth-check not authenticated: {result!r}"[:300]
    return True, (
        "verified auth via broker "
        f"(mode={result.get('mode')}, account_id={result.get('account_id')})"
    )


# ── Final verdict (card 837a409e; RULE #2 ladder — card a5f8db22) ────────


def _final_verdict(checks: dict) -> tuple[int, str]:
    """Probe verdict: exit 0 ONLY when the authenticated round-trip passed.

    Ladder (first match wins):
      2  credentials_not_loaded                     [local, conservative]
      2  access_token_missing_or_placeholder        [local, conservative]
      2  refresh_token_missing_or_placeholder       [local, conservative]
      2  legacy_env_credentials                     (RULE #2 dual-source anomaly)
      2  token_refresh_failed                       (grant dead / network)
      2  auth_roundtrip_failed                      (verified check failed: broker down/refused/unauthenticated)
      1  verified_auth_refresh_skipped              (needed refresh + --no-refresh)
      0  verified_auth_ok_refreshed                 (round-trip + refresh ok)
      0  verified_auth_ok                           (round-trip ok, no refresh due)
    """
    if not checks.get("credentials_loaded"):
        return 2, "credentials_not_loaded"
    if checks.get("token_status") in (TokenStatus.MISSING, TokenStatus.PLACEHOLDER):
        return 2, "access_token_missing_or_placeholder"
    if checks.get("refresh_status") in ("missing", "missing_or_placeholder"):
        return 2, "refresh_token_missing_or_placeholder"
    if checks.get("store_reconciliation", {}).get("status") == "legacy_env_entries":
        return 2, "legacy_env_credentials"
    if checks.get("refresh_action") == "forced_refresh_failed":
        return 2, "token_refresh_failed"
    if checks.get("verified_auth") is not True:
        return 2, "auth_roundtrip_failed"
    if checks.get("refresh_needed") and checks.get("refresh_action") == "skipped_no_refresh_flag":
        return 1, "verified_auth_refresh_skipped"
    if checks.get("refresh_action") == "forced_refresh_ok":
        return 0, "verified_auth_ok_refreshed"
    return 0, "verified_auth_ok"


def main() -> int:
    started_at = time.monotonic()
    timestamp = datetime.now(timezone.utc).isoformat()
    now = datetime.now(timezone.utc)

    parser = argparse.ArgumentParser(description="cTrader credential health probe (hardened)")
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help="observe-only: never call TokenLifecycle.force_refresh (verdict caps at exit 1 when refresh is due)",
    )
    parser.add_argument(
        "--env-path",
        default=None,
        help="override .env path (default: <repo-root>/.env) — ops/verification against another checkout",
    )
    parser.add_argument(
        "--credentials-path",
        default=None,
        help="override canonical store path (default: <repo-root>/data/.credentials)",
    )
    parser.add_argument(
        "--token-state-path",
        default=None,
        help="override token state path (default: <repo-root>/data/token_state.json)",
    )
    args = parser.parse_args()

    env_path = Path(args.env_path) if args.env_path else ENV_PATH
    cred_path = Path(args.credentials_path) if args.credentials_path else CREDENTIALS_JSON_PATH
    token_state_path = Path(args.token_state_path) if args.token_state_path else TOKEN_STATE_PATH

    checks = {
        "credentials_loaded": False,
        "token_status": TokenStatus.MISSING,
        "token_message": "",
        "days_remaining": 0.0,
        "token_hash": None,
        "refresh_status": "missing",
        "api_reachable": False,
        "api_message": "",
        # Keeper + verified-auth fields (card 837a409e; RULE #2 — a5f8db22)
        "store_reconciliation": {},
        "refresh_needed": False,
        "refresh_action": "not_attempted",
        "refresh_message": "",
        "mirror_status": "not_attempted",
        "verified_auth": None,
        "auth_message": "not attempted",
    }

    # 1. Load credentials from the CANONICAL store (C1) without starting engine
    auth = None
    try:
        auth, _ = _build_auth(env_path, cred_path, token_state_path)
        checks["credentials_loaded"] = True
        logger.info("Credentials loaded from canonical store %s (account_id=%s)", cred_path, auth.account_id)
    except CredentialError as exc:
        checks["token_message"] = f"CredentialError: {exc}"
        logger.error("Failed to load credentials: %s", exc)
    except Exception as exc:  # noqa: BLE001
        checks["token_message"] = f"Unexpected credential load error: {exc}"
        logger.exception("Unexpected error loading credentials")

    # 2. Validate access token (LOCAL expiry math — labeled unverified-local)
    if checks["credentials_loaded"]:
        try:
            validation = auth.validate_startup()
            checks["token_status"] = validation.get("status", TokenStatus.MISSING)
            checks["token_message"] = validation.get("message", "")
            checks["days_remaining"] = validation.get("days_remaining", 0.0)
            checks["token_hash"] = validation.get("token_hash")
            logger.info(
                "Token validation (local): status=%s days_remaining=%s",
                checks["token_status"],
                checks["days_remaining"],
            )
        except Exception as exc:  # noqa: BLE001
            checks["token_message"] = f"Token validation error: {exc}"
            logger.exception("Token validation failed")

        # 3. Refresh capability (presence only; avoids invalidating a good token)
        refresh_token = auth.refresh_token
        if not refresh_token:
            checks["refresh_status"] = "missing"
        elif refresh_token.lower() in _PLACEHOLDER_VALUES:
            checks["refresh_status"] = "missing_or_placeholder"
        else:
            checks["refresh_status"] = "ok_but_untested"

    # 4. API reachability (LOCAL — labeled unverified-local)
    checks["api_reachable"], checks["api_message"] = _api_reachable()
    logger.info("API reachability (local): %s", checks["api_message"])

    keeper_ready = (
        checks["credentials_loaded"]
        and checks["refresh_status"] not in ("missing", "missing_or_placeholder")
        and auth is not None
    )

    # 5-6. Keeper: single-source drift check, then refresh via TokenLifecycle if due
    if keeper_ready:
        cred_mgr = CredentialManager(credentials_path=cred_path, env_path=env_path)

        checks["store_reconciliation"] = _reconcile_stores(cred_mgr, env_path, cred_path)
        logger.info("Store drift check: %s", checks["store_reconciliation"].get("status"))

        reconcile_status = checks["store_reconciliation"].get("status")
        if reconcile_status == "legacy_env_entries":
            # RULE #2: legacy .env CTRADER_* entries are an anomaly — loud
            # error (logged by the drift check), refresh refused, verdict 2.
            checks["refresh_action"] = "refused_legacy_env_entries"
            checks["refresh_message"] = "refresh refused: legacy .env CTRADER_* entries present (single-source violation)"
            logger.error("Refusing refresh: legacy .env credential entries present (RULE #2)")
        elif reconcile_status in ("credentials_store_unreadable", "failed"):
            checks["refresh_action"] = "forced_refresh_failed"
            checks["refresh_message"] = "canonical store unreadable; refusing refresh on ambiguous pair"
            logger.error("Refusing refresh: canonical credential store unreadable")
        else:
            try:
                env_store = CredentialStore(env_path, credentials_path=cred_path)
                gate = _refresh_gate(env_store, refresh_enabled=not args.no_refresh, now=now)
            except Exception as exc:  # noqa: BLE001 — dual-source RuntimeError et al.
                gate = {
                    "needed": False,
                    "action": "forced_refresh_failed",
                    "message": f"credential store resolution failed: {exc}"[:300],
                    "mirror_status": "not_applicable_single_store",
                }
                logger.error("Credential store resolution failed: %s", exc)
            checks["refresh_needed"] = gate["needed"]
            checks["refresh_action"] = gate["action"]
            checks["refresh_message"] = gate["message"]
            checks["mirror_status"] = gate.get("mirror_status", "not_applicable_single_store")
            logger.info("Token refresh gate: action=%s", gate["action"])

            # 7. VERIFIED authentication: real ProtoOAApplicationAuth round-trip.
            # App credentials are unaffected by token rotation, so the
            # pre-refresh CTraderAuth snapshot carries the right client
            # id/secret. App auth does not use the access token and does
            # not consume the (app_id, account_id) session slot.
            checks["verified_auth"], checks["auth_message"] = _verified_auth_via_broker()
            logger.info("Authenticated round-trip (via broker): %s", checks["auth_message"])

    exit_code, summary = _final_verdict(checks)
    local_code, local_summary = _overall_status(checks)
    duration_ms = round((time.monotonic() - started_at) * 1000, 2)

    record = {
        "timestamp": timestamp,
        "exit_code": exit_code,
        "status": summary,
        "local_only": {
            "exit_code": local_code,
            "status": local_summary,
            "label": "unverified-local (expiry math + reachability; never drive exit 0)",
        },
        "checks": checks,
        "duration_ms": duration_ms,
    }
    _write_health_record(record)

    logger.info(
        "Probe complete: status=%s exit_code=%d local_only=%s duration_ms=%s",
        summary,
        exit_code,
        local_summary,
        duration_ms,
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
