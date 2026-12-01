"""Unit tests for the hardened cTrader credential probe (card 837a409e).

Covers the verdict logic from the probe hardening, updated for the RULE #2
single-source topology (card a5f8db22, Owner 2026-11-17):

* ``_final_verdict`` — exit 0 requires the authenticated round-trip;
  local-only checks can never produce exit 0 on their own; legacy .env
  CTRADER_* entries (dual-source anomaly) are exit 2.
* ``_needs_refresh`` — absent/unparseable expiry counts as refresh-due
  (manual-token mode).
* ``_reconcile_stores`` — INVERTED drift check: legacy .env entries are a
  LOUD anomaly (no repair, no sync, no writes); a clean .env is the
  healthy end state.
* ``_refresh_gate`` — TokenLifecycle.force_refresh() wiring with the
  canonical-backed CredentialStore persisting the rotation directly to
  data/.credentials; ad-hoc OAuth refresh is never invoked.
* Canonical TTL derivation — rotation evidence + 30d or the stored server
  TTL, never probe time.
* ``_verified_auth_via_broker`` — mocked broker sender (CB2; no SDK, no network).

All stores live under ``tmp_path``; no live credentials, no repo ``data/``
writes (conftest guard), no network.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# Ensure scripts dir is importable (mirrors tests/unit/test_ctrader_scripts.py)
_scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)

from adapters.ctrader.credentials import CredentialManager
from adapters.ctrader.credential_store import CredentialStore
from adapters.ctrader.token_manager import TokenStatus

NOW = datetime.now(timezone.utc)

FAKE_ENV = {
    "CTRADER_OPENAPI_CLIENT_ID": "fake-client-id",
    "CTRADER_OPENAPI_CLIENT_SECRET": "fake-client-secret",
    "CTRADER_OPENAPI_ACCESS_TOKEN": "fake-access-token-value",
    "CTRADER_OPENAPI_REFRESH_TOKEN": "fake-refresh-token-value",
    "CTRADER_OPENAPI_ACCOUNT_ID": "123456",
    "CTRADER_OPENAPI_TRADER_LOGIN": "654321",
}


@pytest.fixture
def probe_module():
    return importlib.import_module("ctrader_credential_probe")


def _write_env(path: Path, expires_at: str | None = None, **overrides) -> Path:
    lines = [f"{k}={v}" for k, v in FAKE_ENV.items()]
    for key, val in overrides.items():
        lines = [ln for ln in lines if not ln.startswith(f"{key}=")]
        lines.append(f"{key}={val}")
    lines.append(f"CTRADER_OPENAPI_TOKEN_EXPIRES_AT={expires_at if expires_at is not None else '0'}")
    path.write_text("\n".join(lines) + "\n")
    return path


def _write_credentials_json(
    path: Path,
    *,
    last_refreshed: str | None = None,
    refresh_token: str = "fake-refresh-token-value",
    access_token: str = "fake-access-token-value",
) -> Path:
    data = {
        "version": 1,
        "client_id": "fake-client-id",
        "client_secret": "fake-client-secret",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "account_id": "123456",
        "trader_login": "654321",
    }
    if last_refreshed is not None:
        data["last_refreshed"] = last_refreshed
    path.write_text(json.dumps(data))
    return path


def _make_stores(
    tmp_path: Path,
    *,
    cred_refreshed: str | None = None,
    legacy_env: bool = False,
):
    """RULE #2 topology fixture: clean .env (zero CTRADER_* keys) + canonical
    JSON store. ``legacy_env=True`` seeds the pre-migration state (legacy
    CTRADER_* entries present) for anomaly/bootstrap tests."""
    if legacy_env:
        env_path = _write_env(tmp_path / ".env", expires_at="0")
    else:
        env_path = tmp_path / ".env"
        env_path.write_text("AYUMI_PGHOST=localhost\nAYUMI_PGPORT=5432\n")
    cred_path = tmp_path / "credentials"
    _write_credentials_json(
        cred_path,
        last_refreshed=cred_refreshed if cred_refreshed is not None else NOW.isoformat(),
    )
    cred_mgr = CredentialManager(cred_path, env_path)
    return env_path, cred_path, cred_mgr


def _base_checks(**overrides) -> dict:
    checks = {
        "credentials_loaded": True,
        "token_status": TokenStatus.OK,
        "token_message": "ok",
        "days_remaining": 30.0,
        "token_hash": "abc123",
        "refresh_status": "ok_but_untested",
        "api_reachable": True,
        "api_message": "reachable",
        "store_reconciliation": {"status": "env_clean"},
        "refresh_needed": False,
        "refresh_action": "not_needed",
        "refresh_message": "",
        "mirror_status": "not_applicable_single_store",
        "verified_auth": True,
        "auth_message": "ProtoOAApplicationAuth verified",
    }
    checks.update(overrides)
    return checks


# ── _final_verdict: exit 0 requires the authenticated round-trip ──────────


class TestFinalVerdict:
    def test_verified_auth_ok(self, probe_module):
        code, status = probe_module._final_verdict(_base_checks())
        assert (code, status) == (0, "verified_auth_ok")

    def test_verified_auth_ok_after_refresh(self, probe_module):
        code, status = probe_module._final_verdict(
            _base_checks(refresh_needed=True, refresh_action="forced_refresh_ok", mirror_status="ok")
        )
        assert (code, status) == (0, "verified_auth_ok_refreshed")

    def test_local_checks_alone_can_never_exit_zero(self, probe_module):
        """THE card-837a409e regression: old probe reported healthy on local
        math alone while the grant was dead. verified_auth=None must be 2."""
        checks = _base_checks(verified_auth=None, auth_message="not attempted")
        code, status = probe_module._final_verdict(checks)
        assert code == 2
        assert status == "auth_roundtrip_failed"

    def test_roundtrip_failure_is_broken(self, probe_module):
        code, status = probe_module._final_verdict(_base_checks(verified_auth=False, auth_message="boom"))
        assert (code, status) == (2, "auth_roundtrip_failed")

    def test_refresh_failure_is_broken_even_if_roundtrip_ran(self, probe_module):
        checks = _base_checks(refresh_needed=True, refresh_action="forced_refresh_failed")
        code, status = probe_module._final_verdict(checks)
        assert (code, status) == (2, "token_refresh_failed")

    def test_needed_refresh_skipped_is_degraded_not_healthy(self, probe_module):
        checks = _base_checks(refresh_needed=True, refresh_action="skipped_no_refresh_flag")
        code, status = probe_module._final_verdict(checks)
        assert (code, status) == (1, "verified_auth_refresh_skipped")

    def test_legacy_env_entries_is_broken(self, probe_module):
        """RULE #2: legacy .env CTRADER_* entries (dual source) = exit 2."""
        checks = _base_checks(
            store_reconciliation={
                "status": "legacy_env_entries",
                "env_ctrader_keys": ["CTRADER_OPENAPI_ACCESS_TOKEN"],
            }
        )
        code, status = probe_module._final_verdict(checks)
        assert (code, status) == (2, "legacy_env_credentials")

    def test_credentials_not_loaded(self, probe_module):
        code, status = probe_module._final_verdict(_base_checks(credentials_loaded=False))
        assert (code, status) == (2, "credentials_not_loaded")

    def test_placeholder_access_token(self, probe_module):
        checks = _base_checks(token_status=TokenStatus.PLACEHOLDER)
        code, status = probe_module._final_verdict(checks)
        assert (code, status) == (2, "access_token_missing_or_placeholder")

    def test_missing_refresh_token(self, probe_module):
        checks = _base_checks(refresh_status="missing_or_placeholder")
        code, status = probe_module._final_verdict(checks)
        assert (code, status) == (2, "refresh_token_missing_or_placeholder")


# ── _needs_refresh: absent expiry is refresh-due ──────────────────────────


class TestNeedsRefresh:
    def test_absent_expires_at_is_refresh_due(self, probe_module):
        assert probe_module._needs_refresh(None, NOW) is True

    def test_far_future_expiry_is_not_due(self, probe_module):
        assert probe_module._needs_refresh(NOW + timedelta(days=30), NOW) is False

    def test_within_buffer_is_due(self, probe_module):
        assert probe_module._needs_refresh(NOW + timedelta(days=4), NOW) is True

    def test_expired_is_due(self, probe_module):
        assert probe_module._needs_refresh(NOW - timedelta(hours=1), NOW) is True

    def test_naive_expiry_treated_as_utc(self, probe_module):
        naive = datetime.now() + timedelta(days=1)  # naive, within 5d buffer
        assert probe_module._needs_refresh(naive, NOW) is True


# ── _reconcile_stores: inverted drift check (RULE #2) ─────────────────────


class TestReconcileStores:
    def test_env_clean_when_no_legacy_entries(self, probe_module, tmp_path):
        env_path, cred_path, cred_mgr = _make_stores(tmp_path)
        report = probe_module._reconcile_stores(cred_mgr, env_path, cred_path)
        assert report["status"] == "env_clean"
        assert report["env_ctrader_keys"] == []
        expected_fp = probe_module._fingerprint("fake-refresh-token-value")
        assert report["credentials_refresh_fingerprint"] == expected_fp

    def test_legacy_env_entries_are_loud_anomaly_with_no_repair(self, probe_module, tmp_path):
        """Inversion: legacy entries = ERROR, never a sync source. The check
        must not repair, sync, or write either store."""
        env_path, cred_path, cred_mgr = _make_stores(tmp_path, legacy_env=True)
        before_env = env_path.read_text()
        before_cred = cred_path.read_text()

        report = probe_module._reconcile_stores(cred_mgr, env_path, cred_path)

        assert report["status"] == "legacy_env_entries"
        assert "CTRADER_OPENAPI_ACCESS_TOKEN" in report["env_ctrader_keys"]
        assert "CTRADER_OPENAPI_REFRESH_TOKEN" in report["env_ctrader_keys"]
        # No repair: both stores byte-identical after the check
        assert env_path.read_text() == before_env
        assert cred_path.read_text() == before_cred

    def test_empty_or_commented_legacy_lines_not_flagged(self, probe_module, tmp_path):
        env_path = tmp_path / ".env"
        env_path.write_text(
            "CTRADER_OPENAPI_ACCESS_TOKEN=\n"
            "# CTRADER_OPENAPI_REFRESH_TOKEN=commented-out\n"
            "AYUMI_PGHOST=localhost\n"
        )
        cred_path = tmp_path / "credentials"
        _write_credentials_json(cred_path, last_refreshed=NOW.isoformat())
        cred_mgr = CredentialManager(cred_path, env_path)

        report = probe_module._reconcile_stores(cred_mgr, env_path, cred_path)
        assert report["status"] == "env_clean"

    def test_unreadable_credentials_store(self, probe_module, tmp_path):
        env_path = tmp_path / ".env"
        env_path.write_text("AYUMI_PGHOST=localhost\n")
        cred_mgr = CredentialManager(tmp_path / "missing", env_path)
        report = probe_module._reconcile_stores(cred_mgr, env_path, tmp_path / "missing")
        assert report["status"] == "credentials_store_unreadable"

    def test_report_never_contains_credential_values(self, probe_module, tmp_path):
        env_path, cred_path, cred_mgr = _make_stores(tmp_path, legacy_env=True)
        report = probe_module._reconcile_stores(cred_mgr, env_path, cred_path)
        blob = json.dumps(report)
        assert "fake-refresh-token-value" not in blob
        assert "fake-access-token-value" not in blob
        assert "fake-client-secret" not in blob


# ── _refresh_gate: TokenLifecycle wiring (canonical store) ────────────────


class _FakeLifecycle:
    """Stands in for TokenLifecycle — persists via CredentialStore.update_tokens
    exactly like the real _do_refresh_inner does (rotation + persistence)."""

    instances: list = []

    def __init__(self, credential_store, **kwargs):
        self._store = credential_store
        type(self).instances.append(self)

    def force_refresh(self) -> str:
        self._store.update_tokens("fake-fresh-access-token", "fake-fresh-refresh-token", 7200)
        return "fake-fresh-access-token"


@pytest.fixture(autouse=True)
def _reset_fake_lifecycle():
    _FakeLifecycle.instances = []
    yield
    _FakeLifecycle.instances = []


class TestRefreshGate:
    def test_not_needed_when_far_future(self, probe_module, tmp_path, monkeypatch):
        monkeypatch.setattr(probe_module, "TokenLifecycle", _FakeLifecycle)
        refreshed = NOW - timedelta(days=4)  # derived expiry = NOW + 26d
        env_path, cred_path, _ = _make_stores(tmp_path, cred_refreshed=refreshed.isoformat())
        env_store = CredentialStore(env_path, credentials_path=cred_path)
        gate = probe_module._refresh_gate(env_store, refresh_enabled=True, now=NOW)
        assert gate["action"] == "not_needed"
        assert gate["needed"] is False
        assert _FakeLifecycle.instances == []  # never constructed

    def _bare_store(self, tmp_path):
        """Canonical store with NO rotation evidence (no last_refreshed)."""
        env_path, cred_path, _ = _make_stores(tmp_path)
        cred_path.write_text(json.dumps({
            "version": 1,
            "client_id": "fake-client-id",
            "client_secret": "fake-client-secret",
            "access_token": "fake-access-token-value",
            "refresh_token": "fake-refresh-token-value",
            "account_id": "123456",
            "trader_login": "654321",
        }))
        return CredentialStore(env_path, credentials_path=cred_path), env_path, cred_path

    def test_absent_expiry_triggers_force_refresh_into_canonical_store(self, probe_module, tmp_path, monkeypatch):
        """No rotation evidence anywhere → refresh-due; the rotated pair is
        persisted DIRECTLY to the canonical store and .env stays clean."""
        monkeypatch.setattr(probe_module, "TokenLifecycle", _FakeLifecycle)
        env_store, env_path, cred_path = self._bare_store(tmp_path)

        gate = probe_module._refresh_gate(env_store, refresh_enabled=True, now=NOW)

        assert gate["needed"] is True
        assert gate["action"] == "forced_refresh_ok"
        assert gate["mirror_status"] == "not_applicable_single_store"
        assert len(_FakeLifecycle.instances) == 1  # constructed exactly once

        # Persistence landed in the canonical store (sanctioned writer)
        synced = json.loads(cred_path.read_text())
        assert synced["access_token"] == "fake-fresh-access-token"
        assert synced["refresh_token"] == "fake-fresh-refresh-token"
        assert "last_refreshed" in synced
        assert "expires_at" in synced

        # RULE #2: runtime .env stays clean — no CTRADER_* mirror re-created
        assert "CTRADER_" not in env_path.read_text()

    def test_refresh_error_maps_to_failed(self, probe_module, tmp_path, monkeypatch):
        class _Failing(_FakeLifecycle):
            def force_refresh(self):
                raise probe_module.TokenRefreshError("Refresh token invalid — manual intervention required", retry=False)

        monkeypatch.setattr(probe_module, "TokenLifecycle", _Failing)
        env_store, _env_path, cred_path = self._bare_store(tmp_path)
        gate = probe_module._refresh_gate(env_store, refresh_enabled=True, now=NOW)
        assert gate["action"] == "forced_refresh_failed"
        assert "invalid" in gate["message"].lower()
        # Canonical store untouched by the failed refresh
        assert json.loads(cred_path.read_text())["access_token"] == "fake-access-token-value"

    def test_no_refresh_flag_skips_lifecycle(self, probe_module, tmp_path, monkeypatch):
        monkeypatch.setattr(probe_module, "TokenLifecycle", _FakeLifecycle)
        env_store, _env_path, cred_path = self._bare_store(tmp_path)
        gate = probe_module._refresh_gate(env_store, refresh_enabled=False, now=NOW)
        assert gate["needed"] is True
        assert gate["action"] == "skipped_no_refresh_flag"
        assert _FakeLifecycle.instances == []
        # stores untouched
        assert json.loads(cred_path.read_text())["access_token"] == "fake-access-token-value"


# ── _verified_auth_via_broker: mocked broker round-trip (CB2) ─────────────


class TestVerifiedAuthViaBroker:
    def test_success_via_mocked_broker(self, probe_module):
        calls = []

        def fake_sender():
            calls.append(1)
            return {"authenticated": True, "mode": "app_auth_roundtrip",
                    "account_id": 123456}

        ok, msg = probe_module._verified_auth_via_broker(sender=fake_sender)
        assert ok is True
        assert "broker" in msg and "123456" in msg
        assert calls == [1]

    def test_unauthenticated_is_failure(self, probe_module):
        def fake_sender():
            return {"authenticated": False}

        ok, msg = probe_module._verified_auth_via_broker(sender=fake_sender)
        assert ok is False
        assert "not authenticated" in msg

    def test_broker_down_is_failure(self, probe_module):
        def fake_sender():
            raise RuntimeError("broker socket absent — broker DOWN")

        ok, msg = probe_module._verified_auth_via_broker(sender=fake_sender)
        assert ok is False
        assert "fail-closed" in msg
        assert "DOWN" in msg

    def test_placeholder_socket_default_is_pinned_to_project_root(
        self, probe_module, monkeypatch
    ):
        """Card 19c0e511: a ``/home/<user>/`` placeholder default must never
        leak into the broker socket path — the probe pins it to its own
        project root instead (broker IPC only; RULE #1 untouched)."""
        import ctrader_broker.config as broker_config
        captured = {}

        class _RecordingClient:
            def __init__(self, socket_path=None):
                captured["socket_path"] = str(socket_path)

            def request(self, method):
                assert method == "auth-check"
                return {"authenticated": True, "mode": "session_state",
                        "account_id": 123456}

        monkeypatch.setattr(
            broker_config,
            "default_socket_path",
            lambda environ=None: Path("/home/<user>/projects/Ayumi/data/ctrader-broker.sock"),
        )
        import ctrader_broker as broker_pkg
        monkeypatch.setattr(broker_pkg, "BrokerClient", _RecordingClient)

        ok, msg = probe_module._verified_auth_via_broker(sender=None)
        assert ok is True
        resolved = captured["socket_path"]
        assert "<user>" not in resolved
        assert resolved == str(
            probe_module.project_root / "data" / "ctrader-broker.sock"
        )


# ── main(): wiring end-to-end with mocked auth round-trip ─────────────────


class _FakeAuth:
    """Stands in for CTraderAuth — non-placeholder credentials only."""

    account_id = 123456
    refresh_token = "fake-refresh-token-value"
    client_id = "fake-client-id"
    client_secret = "fake-client-secret"

    def validate_startup(self):
        return {"status": TokenStatus.OK, "message": "ok", "days_remaining": 30.0, "token_hash": "abc123"}


class TestMain:
    def _run_main(self, probe_module, tmp_path, monkeypatch, roundtrip_result):
        env_path, cred_path, _ = _make_stores(tmp_path, cred_refreshed=(NOW - timedelta(days=4)).isoformat())
        out_path = tmp_path / "health.jsonl"
        monkeypatch.setattr(probe_module, "ENV_PATH", env_path)
        monkeypatch.setattr(probe_module, "CREDENTIALS_JSON_PATH", cred_path)
        monkeypatch.setattr(probe_module, "TOKEN_STATE_PATH", tmp_path / "token_state.json")
        monkeypatch.setattr(probe_module, "OUTPUT_PATH", out_path)
        monkeypatch.setattr(probe_module, "_build_auth", lambda e, c, t: (_FakeAuth(), None))
        monkeypatch.setattr(probe_module, "_api_reachable", lambda url=probe_module.CTRADER_OAUTH_REFRESH_URL, timeout=10.0: (True, "API reachable"))
        monkeypatch.setattr(probe_module, "_verified_auth_via_broker", lambda sender=None: roundtrip_result)
        monkeypatch.setattr("sys.argv", ["ctrader_credential_probe.py"])
        return probe_module.main(), out_path

    def test_exit_zero_requires_roundtrip_pass(self, probe_module, tmp_path, monkeypatch):
        code, out_path = self._run_main(
            probe_module, tmp_path, monkeypatch, (True, "ProtoOAApplicationAuth verified on demo.ctraderapi.com:5035")
        )
        assert code == 0
        record = json.loads(out_path.read_text().strip().splitlines()[-1])
        assert record["status"] == "verified_auth_ok"
        assert record["checks"]["verified_auth"] is True
        assert "unverified-local" in record["local_only"]["label"]

    def test_roundtrip_failure_gives_exit_two(self, probe_module, tmp_path, monkeypatch):
        code, out_path = self._run_main(
            probe_module, tmp_path, monkeypatch, (False, "app-auth round-trip failed: refused")
        )
        assert code == 2
        record = json.loads(out_path.read_text().strip().splitlines()[-1])
        assert record["status"] == "auth_roundtrip_failed"


# ── RULE #2: canonical TTL derivation + gate skip (card a5f8db22) ─────────


class TestCanonicalTtlDerivation:
    """Expiry is rotation evidence + 30d or the stored server TTL — never probe time."""

    def _store(self, tmp_path, cred_refreshed=None, expires_at=None):
        env_path, cred_path, _ = _make_stores(tmp_path, cred_refreshed=cred_refreshed)
        data = json.loads(cred_path.read_text())
        if expires_at is not None:
            data["expires_at"] = expires_at
        if cred_refreshed is None:
            data.pop("last_refreshed", None)
        cred_path.write_text(json.dumps(data))
        return CredentialStore(env_path, credentials_path=cred_path)

    def test_expiry_derived_from_last_refreshed(self, probe_module, tmp_path):
        refreshed = NOW - timedelta(days=1)
        store = self._store(tmp_path, cred_refreshed=refreshed.isoformat())
        creds = store.load()
        expected = refreshed + probe_module.TOKEN_TTL
        assert creds.expires_at is not None
        assert abs((creds.expires_at - expected).total_seconds()) < 1
        # The 11-17 regression guard: NOT approximately probe time
        assert abs((creds.expires_at - NOW).total_seconds()) > 25 * 86400

    def test_annotation_suffix_tolerated(self, probe_module, tmp_path):
        refreshed = NOW - timedelta(days=2)
        store = self._store(tmp_path, cred_refreshed=f"{refreshed.isoformat()} (owner portal re-auth)")
        creds = store.load()
        expected = refreshed + probe_module.TOKEN_TTL
        assert creds.expires_at is not None
        assert abs((creds.expires_at - expected).total_seconds()) < 1

    def test_stored_expires_at_wins_over_derivation(self, probe_module, tmp_path):
        """A persisted server TTL (real refresh) beats the derived one."""
        stored = NOW + timedelta(days=20)
        refreshed = NOW - timedelta(days=1)
        store = self._store(tmp_path, cred_refreshed=refreshed.isoformat(), expires_at=stored.isoformat())
        creds = store.load()
        assert abs((creds.expires_at - stored).total_seconds()) < 1

    def test_no_evidence_is_none_and_refresh_due(self, probe_module, tmp_path):
        store = self._store(tmp_path, cred_refreshed=None)
        creds = store.load()
        assert creds.expires_at is None
        assert probe_module._needs_refresh(creds.expires_at, NOW) is True


class TestC1RefreshGateSkip:
    """AC4: the refresh gate must not fire while >5d remain (derived TTL)."""

    def test_gate_skips_with_26d_remaining(self, probe_module, tmp_path, monkeypatch):
        monkeypatch.setattr(probe_module, "TokenLifecycle", _FakeLifecycle)
        refreshed = NOW - timedelta(days=4)  # expiry = NOW + 26d
        env_path, cred_path, _ = _make_stores(tmp_path, cred_refreshed=refreshed.isoformat())
        env_store = CredentialStore(env_path, credentials_path=cred_path)
        gate = probe_module._refresh_gate(env_store, refresh_enabled=True, now=NOW)
        assert gate["needed"] is False
        assert gate["action"] == "not_needed"
        assert "refresh skipped" in gate["message"]
        assert _FakeLifecycle.instances == []  # forced refresh never constructed

    def test_gate_skips_just_over_buffer(self, probe_module, tmp_path, monkeypatch):
        monkeypatch.setattr(probe_module, "TokenLifecycle", _FakeLifecycle)
        refreshed = NOW - timedelta(days=25, seconds=-60)  # expiry = 5d + 60s
        env_path, cred_path, _ = _make_stores(tmp_path, cred_refreshed=refreshed.isoformat())
        env_store = CredentialStore(env_path, credentials_path=cred_path)
        gate = probe_module._refresh_gate(env_store, refresh_enabled=True, now=NOW)
        assert gate["needed"] is False
        assert _FakeLifecycle.instances == []

    def test_gate_still_fires_within_buffer(self, probe_module, tmp_path, monkeypatch):
        monkeypatch.setattr(probe_module, "TokenLifecycle", _FakeLifecycle)
        refreshed = NOW - timedelta(days=25, seconds=1)  # expiry = 5d − 1s
        env_path, cred_path, _ = _make_stores(tmp_path, cred_refreshed=refreshed.isoformat())
        env_store = CredentialStore(env_path, credentials_path=cred_path)
        gate = probe_module._refresh_gate(env_store, refresh_enabled=True, now=NOW)
        assert gate["needed"] is True
        assert len(_FakeLifecycle.instances) == 1


# ── C1: canonical-store loading (no false-positive dual-source ERROR) ─────


class TestC1CanonicalStoreLoading:
    """AC3: no dual-source ERROR — the probe loads the canonical JSON store
    directly and never runs CredentialManager.startup_check()."""

    def test_build_auth_loads_canonical_store_without_dual_source_error(
        self, probe_module, tmp_path, caplog
    ):
        from adapters.ctrader.auth import CTraderAuth

        env_path, cred_path, _ = _make_stores(
            tmp_path, cred_refreshed=(NOW - timedelta(days=4)).isoformat()
        )
        with caplog.at_level("ERROR"):
            auth, cred_mgr = probe_module._build_auth(
                env_path, cred_path, tmp_path / "token_state.json"
            )
        assert isinstance(auth, CTraderAuth)
        assert auth.account_id == 123456
        dual_errors = [r for r in caplog.records if "Dual source" in r.getMessage()]
        assert dual_errors == []

    def test_build_auth_completes_migration_when_json_missing(
        self, probe_module, tmp_path, caplog
    ):
        # Legacy fallback bootstrap: JSON store missing → migrate_from_env()
        # creates it AND removes the .env entries (RULE #2, by construction).
        env_path = _write_env(tmp_path / ".env", expires_at=(NOW + timedelta(days=26)).isoformat())
        cred_path = tmp_path / "credentials"
        with caplog.at_level("ERROR"):
            auth, _ = probe_module._build_auth(env_path, cred_path, tmp_path / "token_state.json")
        assert cred_path.exists()
        migrated = json.loads(cred_path.read_text())
        assert migrated["access_token"] == "fake-access-token-value"
        # RULE #2: migration removes the legacy entries from .env by construction
        assert "CTRADER_OPENAPI_ACCESS_TOKEN" not in env_path.read_text()
        dual_errors = [r for r in caplog.records if "Dual source" in r.getMessage()]
        assert dual_errors == []

    def test_main_end_to_end_no_dual_source_error_exit_zero(
        self, probe_module, tmp_path, monkeypatch, caplog
    ):
        """AC1/AC3 analog with real store loading: in-sync stores, mocked
        round-trip → exit 0, no dual-source ERROR anywhere in the log."""
        env_path, cred_path, _ = _make_stores(
            tmp_path, cred_refreshed=(NOW - timedelta(days=4)).isoformat()
        )
        out_path = tmp_path / "health.jsonl"
        monkeypatch.setattr(probe_module, "ENV_PATH", env_path)
        monkeypatch.setattr(probe_module, "CREDENTIALS_JSON_PATH", cred_path)
        monkeypatch.setattr(probe_module, "TOKEN_STATE_PATH", tmp_path / "token_state.json")
        monkeypatch.setattr(probe_module, "OUTPUT_PATH", out_path)
        monkeypatch.setattr(
            probe_module,
            "_api_reachable",
            lambda url=probe_module.CTRADER_OAUTH_REFRESH_URL, timeout=10.0: (True, "API reachable"),
        )
        monkeypatch.setattr(
            probe_module,
            "_verified_auth_via_broker",
            lambda sender=None: (True, "verified auth via broker (mode=app_auth_roundtrip, account_id=123456)"),
        )
        monkeypatch.setattr("sys.argv", ["ctrader_credential_probe.py"])
        with caplog.at_level("ERROR"):
            code = probe_module.main()
        assert code == 0
        record = json.loads(out_path.read_text().strip().splitlines()[-1])
        assert record["status"] == "verified_auth_ok"
        assert record["checks"]["store_reconciliation"]["status"] == "env_clean"
        dual_errors = [r for r in caplog.records if "Dual source" in r.getMessage()]
        assert dual_errors == []
