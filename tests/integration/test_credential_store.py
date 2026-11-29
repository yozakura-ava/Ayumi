"""Tests for CredentialStore — process interface for the canonical store.

RULE #2 topology (card a5f8db22, Owner 2026-11-17): ``data/.credentials``
(JSON, via CredentialManager) is the ONE credential source; this store is
how processes read and refresh it. ``.env`` CTRADER_* entries are a legacy
bootstrap surface only; a dual-source state raises loudly.

All tests use tmp_path; no real credential files are touched. The legacy
.env tests exercise the pre-migration bootstrap path; the canonical
section covers the RULE #2 end state.

Note: thread-safety behavior of CredentialStore's internal lock is inherited
from threading.Lock (stdlib) and covered by other test suites — not retested
here to avoid interaction with watchdog-based tests that run later in the
session.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from adapters.ctrader.credential_store import CredentialStore
from adapters.ctrader.credentials import CredentialError

VALID_ENV = """\
CTRADER_OPENAPI_CLIENT_ID="test_client_id"
CTRADER_OPENAPI_CLIENT_SECRET="test_secret"
CTRADER_OPENAPI_ACCESS_TOKEN="test_access_token"
CTRADER_OPENAPI_REFRESH_TOKEN="test_refresh_token"
CTRADER_OPENAPI_ACCOUNT_ID=12345678
CTRADER_OPENAPI_TRADER_LOGIN=10000002
CTRADER_OPENAPI_TOKEN_EXPIRES_AT=2026-12-31T23:59:59+00:00
"""


def _make_store(tmp_path: Path, env_name: str = ".env") -> CredentialStore:
    """Build a CredentialStore rooted in tmp_path."""
    return CredentialStore(env_path=str(tmp_path / env_name))


def _write_env(env_path: Path, content: str = VALID_ENV) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(content)


def test_load_from_env(tmp_path):
    """Load valid credentials from .env — all fields correct."""
    env_path = tmp_path / ".env"
    _write_env(env_path)

    store = CredentialStore(env_path=str(env_path))
    creds = store.load()

    assert creds.client_id == "test_client_id"
    assert creds.client_secret == "test_secret"  # noqa: S105
    assert creds.access_token == "test_access_token"  # noqa: S105
    assert creds.refresh_token == "test_refresh_token"  # noqa: S105
    assert creds.account_id == 12345678
    assert creds.trader_login == 10000002
    assert creds.expires_at is not None
    assert creds.expires_at.year == 2026


def test_caches_after_load(tmp_path):
    """load() populates cache; get() returns same instance without re-reading."""
    env_path = tmp_path / ".env"
    _write_env(env_path)

    store = CredentialStore(env_path=str(env_path))
    creds1 = store.load()
    creds2 = store.get()

    # Same object identity (cached)
    assert creds1 is creds2


def test_update_tokens_computes_expires_at(tmp_path):
    """update_tokens(expires_in=3600) → expires_at ~1h from now."""
    env_path = tmp_path / ".env"
    _write_env(env_path)

    store = CredentialStore(env_path=str(env_path))
    store.load()

    before = datetime.now(timezone.utc)
    store.update_tokens("new_access", "new_refresh", expires_in=3600)
    after = datetime.now(timezone.utc)

    creds = store.get()
    assert creds.access_token == "new_access"  # noqa: S105
    assert creds.refresh_token == "new_refresh"  # noqa: S105
    assert creds.expires_at is not None
    delta = creds.expires_at - before
    assert 3590 <= delta.total_seconds() <= 3615
    assert creds.expires_at > before
    assert creds.expires_at <= after + timedelta(seconds=3601)


def test_update_tokens_writes_atomically(tmp_path):
    """After update_tokens, .env on disk has new token values."""
    env_path = tmp_path / ".env"
    _write_env(env_path)

    store = CredentialStore(env_path=str(env_path))
    store.load()
    store.update_tokens("fresh_token", "fresh_refresh", expires_in=7200)

    on_disk = env_path.read_text()
    assert "CTRADER_OPENAPI_ACCESS_TOKEN=fresh_token" in on_disk
    assert "CTRADER_OPENAPI_REFRESH_TOKEN=fresh_refresh" in on_disk
    backup = env_path.with_suffix(".env.token_backup")
    assert backup.exists()
    assert "test_access_token" in backup.read_text()


def test_update_tokens_preserves_other_keys(tmp_path):
    """update_tokens only modifies token keys; other env entries stay intact."""
    env_path = tmp_path / ".env"
    _write_env(env_path)

    store = CredentialStore(env_path=str(env_path))
    store.load()
    store.update_tokens("fresh", "fresh_refresh", expires_in=3600)

    on_disk = env_path.read_text()
    assert "CTRADER_OPENAPI_CLIENT_ID=" in on_disk
    assert "test_client_id" in on_disk
    assert "CTRADER_OPENAPI_ACCOUNT_ID=" in on_disk
    assert "12345678" in on_disk


def test_missing_store_and_no_legacy_env_raises(tmp_path):
    """RULE #2: no canonical store and no legacy .env entries → loud
    CredentialError (nothing to bootstrap from)."""
    env_path = tmp_path / ".env"
    env_path.write_text("AYUMI_UNRELATED=1\n")
    assert not (tmp_path / "data" / ".credentials").exists()

    store = CredentialStore(env_path=str(env_path))
    with pytest.raises(CredentialError):
        store.load()


# ── C1 (card a5f8db22): real-TTL expiry metadata ──────────────────────────


def test_update_tokens_explicit_expires_at_wins(tmp_path):
    """C1: explicit expires_at (reconciliation real-TTL path) is written
    as-is — NOT recomputed from now + expires_in."""
    env_path = tmp_path / ".env"
    _write_env(env_path)

    store = CredentialStore(env_path=str(env_path))
    store.load()
    explicit = datetime(2026, 12, 13, 18, 0, 3, tzinfo=timezone.utc)
    store.update_tokens("new_access", "new_refresh", expires_in=999999, expires_at=explicit)

    creds = store.get()
    assert creds.expires_at == explicit
    assert f"CTRADER_OPENAPI_TOKEN_EXPIRES_AT={explicit.isoformat()}" in env_path.read_text()


def test_update_tokens_without_expiry_removes_line(tmp_path):
    """C1: neither expires_at nor expires_in → the stale TOKEN_EXPIRES_AT
    line is dropped (manual-token mode: absent = assume valid). A stale
    expiry is worse than none."""
    env_path = tmp_path / ".env"
    _write_env(env_path)  # VALID_ENV contains a TOKEN_EXPIRES_AT line

    store = CredentialStore(env_path=str(env_path))
    store.load()
    store.update_tokens("new_access", "new_refresh")

    on_disk = env_path.read_text()
    assert "CTRADER_OPENAPI_TOKEN_EXPIRES_AT" not in on_disk
    assert "CTRADER_OPENAPI_ACCESS_TOKEN=new_access" in on_disk
    assert store.get().expires_at is None


def test_update_tokens_preserves_0600(tmp_path):
    """Ops contract: .env stays 0600 after every write."""
    import os

    env_path = tmp_path / ".env"
    _write_env(env_path)
    os.chmod(env_path, 0o600)

    store = CredentialStore(env_path=str(env_path))
    store.load()
    store.update_tokens("new_access", "new_refresh", expires_in=3600)
    assert env_path.stat().st_mode & 0o777 == 0o600
    store.update_tokens("new_access2", "new_refresh2", expires_at=datetime.now(timezone.utc) + timedelta(days=30))
    assert env_path.stat().st_mode & 0o777 == 0o600


def test_load_absent_expiry_is_manual_token_mode(tmp_path):
    """Env without a TOKEN_EXPIRES_AT line → expires_at None
    (manual-token mode: consumers assume the token valid)."""
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            line
            for line in VALID_ENV.splitlines()
            if not line.startswith("CTRADER_OPENAPI_TOKEN_EXPIRES_AT")
        )
        + "\n"
    )
    store = CredentialStore(env_path=str(env_path))
    creds = store.load()
    assert creds.expires_at is None


# ── RULE #2 (card a5f8db22): canonical store mode ──────────────────────


def _write_canonical(path: Path, **overrides) -> None:
    data = {
        "version": 1,
        "client_id": "test_client_id",
        "client_secret": "test_secret",
        "access_token": "test_access_token",
        "refresh_token": "test_refresh_token",
        "account_id": 12345678,
        "trader_login": 10000002,
        "last_refreshed": "2026-11-13T18:00:03+00:00",
    }
    data.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_load_canonical_derives_expiry_from_last_refreshed(tmp_path):
    """Clean .env + canonical store → expiry = last_refreshed + 30d (real TTL,
    never load time)."""
    env_path = tmp_path / ".env"
    env_path.write_text("AYUMI_UNRELATED=1\n")
    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path)

    store = CredentialStore(env_path=str(env_path))
    creds = store.load()
    assert creds.access_token == "test_access_token"  # noqa: S105
    expected = datetime(2026, 12, 13, 18, 0, 3, tzinfo=timezone.utc)
    assert creds.expires_at == expected


def test_load_canonical_stored_expires_at_wins(tmp_path):
    """A persisted server TTL (real refresh) beats the derived one."""
    env_path = tmp_path / ".env"
    env_path.write_text("AYUMI_UNRELATED=1\n")
    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path, expires_at="2027-01-15T00:00:00+00:00")

    store = CredentialStore(env_path=str(env_path))
    creds = store.load()
    assert creds.expires_at == datetime(2027, 1, 15, tzinfo=timezone.utc)


def test_update_tokens_canonical_writes_json_env_stays_clean(tmp_path):
    """Canonical-mode rotation persists to data/.credentials; the runtime
    .env gains NO CTRADER_* lines; store file stays 0600."""
    env_path = tmp_path / ".env"
    env_path.write_text("AYUMI_UNRELATED=1\n")
    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path)

    store = CredentialStore(env_path=str(env_path))
    store.load()
    store.update_tokens("fresh_access", "fresh_refresh", expires_in=7200)

    data = json.loads(cred_path.read_text())
    assert data["access_token"] == "fresh_access"  # noqa: S105
    assert data["refresh_token"] == "fresh_refresh"  # noqa: S105
    assert "last_refreshed" in data
    assert "expires_at" in data
    fresh = store.get()
    assert fresh.access_token == "fresh_access"  # noqa: S105
    assert fresh.expires_at is not None
    assert "CTRADER_" not in env_path.read_text()
    assert cred_path.stat().st_mode & 0o777 == 0o600


def test_dual_source_raises_loudly(tmp_path):
    """Legacy .env entries alongside the canonical store → RuntimeError with
    key NAMES (never values)."""
    env_path = tmp_path / ".env"
    _write_env(env_path)  # legacy CTRADER_* entries
    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path)

    store = CredentialStore(env_path=str(env_path))
    with pytest.raises(RuntimeError, match="Dual credential source"):
        store.load()


# ── Drift-guard regression (card ed5b52d8, 2026-11-18) ────────────────────
# The 11-17 incident: a long-lived engine booted in legacy-bootstrap mode
# (env keys, no canonical store yet) kept a cached legacy source and wrote
# live refresh tokens back into the runtime .env AFTER C1 scrubbed it and
# established data/.credentials. The write path must re-resolve the store
# at write time so a refresh can never (re)create .env CTRADER_* entries.


def test_refresh_repoints_to_store_after_legacy_boot(tmp_path):
    """Simulated refresh after post-boot migration: store updated, .env
    byte-unchanged (AC-1)."""
    env_path = tmp_path / ".env"
    _write_env(env_path)  # engine boots pre-migration: legacy bootstrap

    store = CredentialStore(env_path=str(env_path))
    store.load()
    assert store._source == "legacy"

    # C1 migration happens while the engine is live: scrub .env, create
    # the canonical store.
    env_before = env_path.read_bytes()
    env_path.write_text("AYUMI_UNRELATED=1\n")
    env_scrubbed = env_path.read_bytes()
    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path)

    store.update_tokens("fresh_access", "fresh_refresh", expires_in=7200)

    # Store got the rotation...
    data = json.loads(cred_path.read_text())
    assert data["access_token"] == "fresh_access"  # noqa: S105
    assert data["refresh_token"] == "fresh_refresh"  # noqa: S105
    # ...and the scrubbed .env is byte-identical — no drift re-created.
    assert env_path.read_bytes() == env_scrubbed
    assert env_before != env_scrubbed  # sanity: scrub actually changed it
    assert "CTRADER_" not in env_path.read_text()


def test_refresh_dual_source_fails_loudly(tmp_path):
    """Legacy-cached engine + .env keys re-appearing + canonical store:
    refresh raises loudly instead of writing anywhere."""
    env_path = tmp_path / ".env"
    _write_env(env_path)
    store = CredentialStore(env_path=str(env_path))
    store.load()

    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path)

    with pytest.raises(RuntimeError, match="Dual credential source"):
        store.update_tokens("fresh_access", "fresh_refresh")
    # Nothing written to either surface.
    data = json.loads(cred_path.read_text())
    assert data["access_token"] != "fresh_access"  # noqa: S105


def test_legacy_writer_refuses_when_canonical_exists(tmp_path):
    """The legacy .env writer itself hard-refuses if the canonical store
    exists — belt-and-braces beneath source re-resolution."""
    from adapters.ctrader.credential_store import CredentialStore as CS

    env_path = tmp_path / ".env"
    _write_env(env_path)
    cred_path = tmp_path / "data" / ".credentials"
    _write_canonical(cred_path)

    store = CS(env_path=str(env_path))
    with pytest.raises(RuntimeError, match="Refusing to write refresh tokens"):
        store._legacy_update_tokens(
            "a", "r", datetime(2026, 12, 1, tzinfo=timezone.utc)
        )
    # Guard fired before any write: .env untouched, no rotation recorded.
    assert env_path.read_text() == VALID_ENV
