"""Tests for T5 — fail loudly on missing live credentials (RULE #2 topology).

The original ``_build_components`` early-returns silently when live
credentials are unavailable, leaving the engine with
``_paper_trader=None`` AND ``_market_feed=None`` — a completely broken
state.  T5 raises a ``RuntimeError`` with an actionable message instead,
listing the missing canonical credential fields.

RULE #2 (card a5f8db22, Owner 2026-11-17): credentials come from the
canonical ``data/.credentials`` store — never ``os.environ``. The
fail-closed check inspects the store's fields (client_id, client_secret,
access_token, account_id); an unreadable store (missing/corrupt/
dual-source) reports every field as missing so the loud failure still
fires. CredentialStore is patched in the engine module namespace so these
tests are hermetic — no repo credential files are read or written.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import adapters.ctrader.forward_test_engine as fte
from adapters.ctrader.forward_test_engine import (
    ForwardTestConfig,
    ForwardTestEngine,
)

_REQUIRED_FIELDS = ("client_id", "client_secret", "access_token", "account_id")


def _ok_store():
    store = MagicMock()
    store.load.return_value = MagicMock(
        client_id="test_client",
        client_secret="test_secret",  # noqa: S106
        access_token="test_token",  # noqa: S106
        account_id=12345,
        refresh_token="test_refresh",  # noqa: S106
        expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )
    return store


@pytest.fixture(autouse=True)
def _hermetic_store(monkeypatch):
    """Default every CredentialStore construction in the engine module to a
    fully-populated canonical store, so tests never touch repo files."""
    monkeypatch.setattr(fte, "CredentialStore", lambda *a, **k: _ok_store())


class TestLoudFailureOnMissingCredentials:
    """The engine must raise, not silently half-build, when live creds are missing."""

    def test_runtime_error_when_live_creds_none(self):
        """If ``_build_live_credentials`` returns None, ``_build_components`` raises RuntimeError."""
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        with patch.object(engine, "_build_live_credentials", return_value=None):
            with pytest.raises(RuntimeError) as excinfo:
                engine._build_components()
        assert "live_mode=True" in str(excinfo.value)

    def test_runtime_error_names_canonical_store_fields(self):
        """Error message names the canonical credential fields and the store."""
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        with patch.object(engine, "_build_live_credentials", return_value=None):
            with pytest.raises(RuntimeError) as excinfo:
                engine._build_components()
        msg = str(excinfo.value)
        assert "data/.credentials" in msg
        for field in _REQUIRED_FIELDS:
            assert field in msg

    def test_runtime_error_lists_specifically_missing_fields(self):
        """If only some fields are missing, the Missing: section names only those."""
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])

        def _partial_describe():
            return ["client_secret", "account_id"]

        with (
            patch.object(engine, "_build_live_credentials", return_value=None),
            patch.object(engine, "_describe_missing_live_creds", side_effect=_partial_describe),
        ):
            with pytest.raises(RuntimeError) as excinfo:
                engine._build_components()
        msg = str(excinfo.value)
        missing_section = msg.split("Missing:")[1].split(".")[0]
        assert "client_secret" in missing_section
        assert "account_id" in missing_section
        assert "client_id" not in missing_section

    def test_runtime_error_suggests_paper_mode_fallback(self):
        """The error message tells operators they can omit --live for paper mode."""
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        with patch.object(engine, "_build_live_credentials", return_value=None):
            with pytest.raises(RuntimeError) as excinfo:
                engine._build_components()
        assert "paper" in str(excinfo.value).lower() or "paper-only" in str(excinfo.value).lower()


class TestPaperModeIsUnaffected:
    """Paper mode must NOT raise on missing canonical creds — it doesn't need them."""

    def test_paper_mode_does_not_invoke_build_live_credentials(self):
        """In paper mode, ``_build_live_credentials`` is not called."""
        cfg = ForwardTestConfig(live_mode=False)
        engine = ForwardTestEngine(config=cfg, strategies=[])

        with patch.object(engine, "_build_live_credentials") as mock_creds:
            engine._build_components()
            mock_creds.assert_not_called()
        assert engine._paper_trader is not None

    def test_paper_mode_constructs_cleanly_with_no_store(self):
        """A paper-mode engine constructs cleanly even when the store is unreadable."""
        def _boom(*a, **k):
            raise RuntimeError("dual credential source")

        cfg = ForwardTestConfig(live_mode=False)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        with patch.object(fte, "CredentialStore", _boom):
            engine._build_components()
        assert engine._api_client is None
        assert engine._market_feed is None
        # PaperTrader should also be paper
        assert engine._paper_trader.is_live_mode is False


class TestDescribeMissingLiveCreds:
    """The helper that names which canonical store fields are missing."""

    def test_all_missing_when_store_unreadable(self, monkeypatch):
        """Missing/corrupt/dual-source store → every field reported missing."""
        def _boom(*a, **k):
            raise RuntimeError("Dual credential source: .env legacy entries")

        monkeypatch.setattr(fte, "CredentialStore", _boom)
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        missing = engine._describe_missing_live_creds()
        assert set(missing) == set(_REQUIRED_FIELDS)

    def test_all_missing_when_store_fields_empty(self, monkeypatch):
        empty_store = MagicMock()
        empty_store.load.return_value = MagicMock(
            client_id="",
            client_secret="",
            access_token="",
            account_id=0,
        )
        monkeypatch.setattr(fte, "CredentialStore", lambda *a, **k: empty_store)
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        missing = engine._describe_missing_live_creds()
        assert set(missing) == set(_REQUIRED_FIELDS)

    def test_only_unset_fields_returned(self, monkeypatch):
        partial_store = MagicMock()
        partial_store.load.return_value = MagicMock(
            client_id="x",
            client_secret="",
            access_token="y",
            account_id=12345,
        )
        monkeypatch.setattr(fte, "CredentialStore", lambda *a, **k: partial_store)
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        missing = engine._describe_missing_live_creds()
        assert "client_id" not in missing
        assert "access_token" not in missing
        assert "account_id" not in missing
        assert "client_secret" in missing

    def test_complete_store_reports_nothing(self, monkeypatch):
        monkeypatch.setattr(fte, "CredentialStore", lambda *a, **k: _ok_store())
        cfg = ForwardTestConfig(live_mode=True)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        assert engine._describe_missing_live_creds() == []
