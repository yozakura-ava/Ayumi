"""Process-facing cTrader credential store (CredentialStore).

Store topology (RULE #2 — card a5f8db22, Owner 2026-11-17):
    ``data/.credentials`` (JSON, via CredentialManager) is the ONE
    authoritative credential store, and THIS class is how processes read
    and refresh it (engine live path, TokenLifecycle, the credential
    probe). ``.env`` CTRADER_OPENAPI_* entries are a legacy bootstrap
    surface only:

    * canonical store present + .env legacy entries  → RuntimeError
      (dual source is an ERROR, never a sync source);
    * canonical store absent + .env legacy entries   → legacy read
      (the pre-migration bootstrap state; run CredentialManager's
      ``migrate_from_env()`` to complete the migration);
    * canonical store present + .env clean           → canonical (the
      normal RULE #2 end state).

    Canonical expiry is real, never clock time: the stored ``expires_at``
    (server-issued TTL persisted by ``update_tokens``) when present, else
    ``last_refreshed + TOKEN_TTL`` (rotation evidence + 30d grant
    lifetime). The 11-17 reconciliation bug (expires_at=probe-time) is
    structurally impossible in this scheme.

    Both files are gitignored and mode 0600.

.env keys (legacy bootstrap parse only):
    CTRADER_OPENAPI_CLIENT_ID
    CTRADER_OPENAPI_CLIENT_SECRET
    CTRADER_OPENAPI_ACCESS_TOKEN
    CTRADER_OPENAPI_REFRESH_TOKEN
    CTRADER_OPENAPI_ACCOUNT_ID
    CTRADER_OPENAPI_TRADER_LOGIN
    CTRADER_OPENAPI_TOKEN_EXPIRES_AT   (ISO-8601 UTC)
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .credentials import CredentialError, CredentialManager

logger = logging.getLogger("ayumi.credentials")

# .env key → field name mapping (legacy bootstrap parse only)
_ENV_KEYS = {
    "CTRADER_OPENAPI_CLIENT_ID": "client_id",
    "CTRADER_OPENAPI_CLIENT_SECRET": "client_secret",
    "CTRADER_OPENAPI_ACCESS_TOKEN": "access_token",
    "CTRADER_OPENAPI_REFRESH_TOKEN": "refresh_token",
    "CTRADER_OPENAPI_ACCOUNT_ID": "account_id",
    "CTRADER_OPENAPI_TRADER_LOGIN": "trader_login",
    "CTRADER_OPENAPI_TOKEN_EXPIRES_AT": "expires_at",
}

# cTrader OAuth access-token grant lifetime (C1, card a5f8db22). Canonical
# expiry derives from rotation evidence + TOKEN_TTL — never probe/write time.
# A real OAuth refresh supersedes this with the server-issued TTL via
# update_tokens(expires_in=...) — persisted as the stored ``expires_at``.
TOKEN_TTL = timedelta(days=30)


@dataclass(frozen=True)
class Credentials:
    """Frozen credential snapshot."""

    client_id: str
    client_secret: str
    access_token: str
    refresh_token: str
    account_id: int
    trader_login: int
    expires_at: Optional[datetime] = None


class CredentialStore:
    """Thread-safe process reader/writer for the canonical credential store.

    RULE #2 (card a5f8db22): ``data/.credentials`` is the only credential
    source of truth. This class resolves the backing store at load time
    (canonical / legacy-bootstrap / loud dual-source error) and routes
    writes to the store it loaded from, so a refresh rotation is always
    persisted to the authoritative copy (Oct-4 burn rule: a refresh whose
    rotation is not persisted burns the grant).
    """

    def __init__(
        self,
        env_path: str | Path = ".env",
        credentials_path: str | Path | None = None,
    ):
        self._path = Path(env_path)
        if credentials_path is not None:
            self._cred_path = Path(credentials_path)
        else:
            self._cred_path = self._path.parent / "data" / ".credentials"
        self._manager = CredentialManager(credentials_path=self._cred_path, env_path=self._path)
        self._lock = threading.Lock()
        self._cached: Credentials | None = None
        self._source: str | None = None  # "canonical" | "legacy" (resolved at load)

    def load(self) -> Credentials:
        """Load credentials (canonical store, or legacy .env bootstrap).

        Caches in memory. Raises loudly on a dual-source state: .env
        legacy CTRADER_* entries are an anomaly to remove, never a source
        to reconcile (RULE #2).
        """
        with self._lock:
            if self._cached is not None:
                return self._cached
            return self._load_unsafe()

    def get(self) -> Credentials:
        """Get cached credentials (loads if needed)."""
        if self._cached is None:
            return self.load()
        return self._cached

    def update_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expires_in: int | None = None,
        *,
        expires_at: Optional[datetime] = None,
    ) -> None:
        """Update tokens in the store this instance loaded from.

        Called by token_lifecycle (server-TTL path: ``expires_in`` carries
        the real OAuth grant lifetime) and by ops tooling (explicit
        ``expires_at``). Canonical mode writes through CredentialManager
        (atomic, 0600, ``last_refreshed`` stamped — the rotation evidence);
        legacy-bootstrap mode rewrites the pre-migration .env atomically
        with a backup, as before — and only while the canonical store
        still does not exist (``_resolve_source`` is re-checked at every
        write; card ed5b52d8).

        expires_at resolution:
          - explicit ``expires_at`` (kwarg) wins as-is;
          - else ``expires_in`` seconds from now (server-issued TTL);
          - both absent → canonical mode persists no ``expires_at`` field
            and readers derive ``last_refreshed + TOKEN_TTL``; legacy mode
            drops the TOKEN_EXPIRES_AT line (manual-token mode).
        """
        if expires_at is None and expires_in is not None:
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        with self._lock:
            # ALWAYS re-resolve the backing store at write time (card
            # ed5b52d8 drift guard). A long-lived engine that booted in
            # legacy-bootstrap mode must never keep writing refreshes into
            # .env after the canonical store appears (11-17 drift
            # recurrence) — re-resolution repoints the write to the store,
            # and a dual-source state fails loudly here.
            source = self._resolve_source()
            # Refresh the cached mode so self._source never goes stale
            # after a write-time repoint (card b9756d79, rin r1 ed5b52d8
            # follow-up): the drift guard may flip the backing store
            # since the last load; readers of _source must see that.
            self._source = source
            if source == "legacy":
                self._legacy_update_tokens(access_token, refresh_token, expires_at)
                current = self._cached or self._load_unsafe()
                self._cached = Credentials(
                    client_id=current.client_id,
                    client_secret=current.client_secret,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    account_id=current.account_id,
                    trader_login=current.trader_login,
                    expires_at=expires_at,
                )
                logger.info(
                    "Tokens written to legacy .env store, expires_at=%s",
                    expires_at.isoformat() if expires_at is not None else "absent (manual-token mode)",
                )
            else:
                self._manager.update_tokens(access_token, refresh_token, expires_at=expires_at)
                self._cached = None
                fresh = self._load_unsafe()
                logger.info(
                    "Tokens written to canonical store %s, expires_at=%s",
                    self._cred_path,
                    fresh.expires_at.isoformat() if fresh.expires_at is not None else "derived",
                )

    # ── Store resolution ───────────────────────────────────────────────────

    def _resolve_source(self) -> str:
        """Decide the backing store. Caller must hold the lock.

        Legacy bootstrap = .env carries credential keys AND no canonical
        store exists. Everything else is canonical; the dual-source state
        raises in :meth:`_load_unsafe`.
        """
        env_has_keys = bool(self._manager.legacy_env_keys())
        canonical_exists = self._cred_path.exists()
        if env_has_keys and canonical_exists:
            raise RuntimeError(self._dual_source_message())
        if env_has_keys:
            return "legacy"
        return "canonical"

    def _dual_source_message(self) -> str:
        keys = ", ".join(self._manager.legacy_env_keys())
        return (
            "Dual credential source: .env still carries legacy CTRADER_* entries "
            f"({keys}) while the canonical store exists at {self._cred_path}. "
            "Remove the .env entries — data/.credentials is the only credential "
            "source (RULE #2, card a5f8db22, 2026-11-17)."
        )

    # ── Canonical mode ─────────────────────────────────────────────────────

    def _load_canonical(self) -> Credentials:
        """Load from the canonical JSON store (caller must hold lock)."""
        data = self._manager.load()  # CredentialError if missing/corrupt
        return Credentials(
            client_id=str(data.get("client_id", "")),
            client_secret=str(data.get("client_secret", "")),
            access_token=str(data.get("access_token", "")),
            refresh_token=str(data.get("refresh_token", "")),
            account_id=_to_int(data.get("account_id")),
            trader_login=_to_int(data.get("trader_login")),
            expires_at=self._canonical_expires_at(data),
        )

    def _canonical_expires_at(self, data: dict) -> Optional[datetime]:
        """Real TTL from the canonical store — never clock time.

        Stored ``expires_at`` (server-issued TTL persisted by a real
        refresh) wins; otherwise ``last_refreshed`` (rotation evidence;
        may carry a human annotation after the timestamp) + TOKEN_TTL.
        """
        raw_expires = str(data.get("expires_at", "")).strip()
        if raw_expires:
            parsed = _parse_iso_utc(raw_expires)
            if parsed is not None:
                return parsed
        refreshed = _parse_iso_utc(str(data.get("last_refreshed", "")).strip())
        if refreshed is not None:
            return refreshed + TOKEN_TTL
        return None

    # ── Legacy bootstrap mode (pre-migration .env only) ────────────────────

    def _load_unsafe(self) -> Credentials:
        """Resolve the store and load (caller must hold lock)."""
        env_has_keys = bool(self._manager.legacy_env_keys())
        canonical_exists = self._cred_path.exists()
        if env_has_keys and canonical_exists:
            # Loud anomaly: two sources is the exact hazard RULE #2 removes.
            raise RuntimeError(self._dual_source_message())
        if env_has_keys:
            creds = self._load_legacy_env()
            self._source = "legacy"
        else:
            creds = self._load_canonical()
            self._source = "canonical"
        self._cached = creds
        return creds

    def _load_legacy_env(self) -> Credentials:
        """Load from a pre-migration .env (no canonical store yet)."""
        if not self._path.exists():
            raise RuntimeError(f"No .env found at {self._path}")

        env_data = self._read_env_file()
        if "access_token" not in env_data or not env_data["access_token"]:
            raise RuntimeError("No CTRADER_OPENAPI_ACCESS_TOKEN in .env — run OAuth setup first")

        return self._dict_to_credentials(env_data)

    def _legacy_update_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expires_at: Optional[datetime],
    ) -> None:
        """Pre-migration .env writer (atomic rewrite + backup, 0600).

        Drift guard (card ed5b52d8): refuses outright if the canonical
        store now exists — a refresh must never (re)create .env
        CTRADER_* entries once ``data/.credentials`` is the source.
        """
        if self._cred_path.exists():
            raise RuntimeError(
                "Refusing to write refresh tokens to .env: canonical store "
                f"exists at {self._cred_path} — data/.credentials is the "
                "only credential writer target (RULE #2, card ed5b52d8)."
            )
        expires_at_str = expires_at.isoformat() if expires_at is not None else None
        # Backup current .env before overwriting
        if self._path.exists():
            backup_path = self._path.with_suffix(".env.token_backup")
            shutil.copy2(str(self._path), str(backup_path))
            logger.debug("Token backup written to %s", backup_path)

        # Read current .env, update only the token lines
        lines = self._path.read_text().splitlines() if self._path.exists() else []

        updated = set()
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#") or "=" not in stripped:
                new_lines.append(line)
                continue
            key, _, _ = stripped.partition("=")
            key = key.strip()
            if key == "CTRADER_OPENAPI_ACCESS_TOKEN":
                new_lines.append(f"{key}={access_token}")
                updated.add(key)
            elif key == "CTRADER_OPENAPI_REFRESH_TOKEN":
                new_lines.append(f"{key}={refresh_token}")
                updated.add(key)
            elif key == "CTRADER_OPENAPI_TOKEN_EXPIRES_AT":
                # When no expiry is known, DROP the line entirely — a stale
                # expiry is worse than none (manual-token mode semantics).
                if expires_at_str is not None:
                    new_lines.append(f"{key}={expires_at_str}")
                updated.add(key)
            else:
                new_lines.append(line)

        if "CTRADER_OPENAPI_ACCESS_TOKEN" not in updated:
            new_lines.append(f"CTRADER_OPENAPI_ACCESS_TOKEN={access_token}")
        if "CTRADER_OPENAPI_REFRESH_TOKEN" not in updated:
            new_lines.append(f"CTRADER_OPENAPI_REFRESH_TOKEN={refresh_token}")
        if "CTRADER_OPENAPI_TOKEN_EXPIRES_AT" not in updated and expires_at_str is not None:
            new_lines.append(f"CTRADER_OPENAPI_TOKEN_EXPIRES_AT={expires_at_str}")

        # Atomic write
        tmp = self._path.with_suffix(".env.tmp")
        tmp.write_text("\n".join(new_lines) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._path)

    # ── Legacy .env parsers (bootstrap only) ───────────────────────────────

    def _read_env_file(self) -> dict:
        """Parse .env into a dict."""
        data: dict[str, str | int | datetime] = {}
        for line in self._path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            # Strip inline comments
            if " #" in value:
                value = value.split(" #")[0].strip()

            if key in _ENV_KEYS:
                field = _ENV_KEYS[key]
                if field in ("account_id", "trader_login"):
                    data[field] = int(value) if value else 0
                elif field == "expires_at":
                    # Parse ISO-8601 datetime; store as datetime object
                    if value:
                        try:
                            data[field] = datetime.fromisoformat(value)
                        except ValueError:
                            logger.warning(
                                "Unparseable CTRADER_OPENAPI_TOKEN_EXPIRES_AT=%r — ignoring",
                                value,
                            )
                else:
                    data[field] = value

        data.setdefault("version", 1)
        return data

    def _dict_to_credentials(self, data: dict) -> Credentials:
        """Convert dict to Credentials dataclass."""
        expires_at = data.get("expires_at")
        # Ensure timezone-aware if present
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return Credentials(
            client_id=str(data.get("client_id", "")),
            client_secret=str(data.get("client_secret", "")),
            access_token=str(data.get("access_token", "")),
            refresh_token=str(data.get("refresh_token", "")),
            account_id=int(data.get("account_id", 0)),
            trader_login=int(data.get("trader_login", 0)),
            expires_at=expires_at,
        )


# ── Module helpers ─────────────────────────────────────────────────────────


def _to_int(value) -> int:
    """Best-effort int conversion for JSON store numeric fields."""
    try:
        return int(value) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp that may carry a human annotation.

    Tolerates e.g. ``2026-11-13T16:52:30Z (owner portal re-auth)`` —
    extracts the leading timestamp. Returns a tz-aware UTC datetime or None.
    """
    if not raw:
        return None
    text = raw.split("(", 1)[0].strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
