"""Card c95c4d22 — store-auth credential gate + fail-closed runner.

- ForwardTestEngine._validate_credentials: OpenAPI (default) transport must
  source credentials from the canonical data/.credentials store (client_id,
  client_secret, access_token, account_id) and must NOT require legacy
  CTRADER_ACCOUNT/CTRADER_PASSWORD env vars. Username/password checks only
  on the deprecated FIX feed path.
- run_wave5_paper_demo: engine.start() returning False must exit non-zero
  (fail-closed), never zombie-idle.

No network, no real credential reads.
"""

from __future__ import annotations

import argparse
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "src" / "forex_bot"))

from adapters.ctrader import forward_test_engine as fte
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
import run_wave5_paper_demo as runner


def _make_engine(live_mode: bool = False, use_fix_feed: bool = False) -> ForwardTestEngine:
    cfg = ForwardTestConfig(
        symbol="EURUSD",
        symbols=["EURUSD"],
        live_mode=live_mode,
        execution_mode="live" if live_mode else "paper",
        openapi_host="demo.ctraderapi.com",
    )
    engine = ForwardTestEngine(config=cfg, strategies=[])
    if use_fix_feed:
        # use_fix_feed is an optional attr (getattr default False = OpenAPI).
        engine._config.use_fix_feed = True
    return engine


class TestStoreAuthCredentialGate:
    def _patch_store(self, monkeypatch, fields: dict):
        creds = types.SimpleNamespace(**{f: fields.get(f, "") for f in (
            "client_id", "client_secret", "access_token", "account_id",
        )})

        class FakeStore:
            def __init__(self, *a, **k):
                pass
            load = staticmethod(lambda: creds)
        monkeypatch.setattr(fte, "CredentialStore", FakeStore)

    def test_openapi_store_auth_passes_without_env_userpass(self, monkeypatch):
        """Owner ruling 2026-11-18: OAuth tokens suffice — no username/password."""
        for k in ("CTRADER_ACCOUNT", "CTRADER_PASSWORD"):
            monkeypatch.delenv(k, raising=False)
        self._patch_store(monkeypatch, {
            "client_id": "cid", "client_secret": "sec",
            "access_token": "tok", "account_id": "123",
        })
        engine = _make_engine(use_fix_feed=False)
        assert engine._validate_credentials() is True

    def test_openapi_missing_store_field_fails_closed(self, monkeypatch):
        for k in ("CTRADER_ACCOUNT", "CTRADER_PASSWORD"):
            monkeypatch.delenv(k, raising=False)
        self._patch_store(monkeypatch, {
            "client_id": "cid", "client_secret": "sec",
            # access_token + account_id missing
        })
        engine = _make_engine(use_fix_feed=False)
        assert engine._validate_credentials() is False

    def test_openapi_unreadable_store_fails_closed(self, monkeypatch):
        for k in ("CTRADER_ACCOUNT", "CTRADER_PASSWORD"):
            monkeypatch.delenv(k, raising=False)

        class FakeStore:
            def __init__(self, *a, **k):
                pass
            def load(self):
                raise RuntimeError("store corrupt")
        monkeypatch.setattr(fte, "CredentialStore", FakeStore)
        engine = _make_engine(use_fix_feed=False)
        assert engine._validate_credentials() is False

    def test_fix_feed_still_requires_username_password(self, monkeypatch):
        """Deprecated FIX path keeps the env username/password checks."""
        for k in ("CTRADER_ACCOUNT", "CTRADER_PASSWORD"):
            monkeypatch.delenv(k, raising=False)
        engine = _make_engine(use_fix_feed=True)
        assert engine._validate_credentials() is False

    def test_fix_feed_with_userpass_passes(self, monkeypatch):
        monkeypatch.setenv("CTRADER_ACCOUNT", "acct")
        monkeypatch.setenv("CTRADER_PASSWORD", "pw")
        monkeypatch.setenv("CTRADER_SENDER_COMP_ID", "QUOTE")
        engine = _make_engine(use_fix_feed=True)
        assert engine._validate_credentials() is True


class TestRunnerFailClosed:
    def _fake_run_args(self, tmp_path):
        return argparse.Namespace(
            config=tmp_path / "roster.yaml", transport="direct", legacy=False,
            dry_run=False,
        )

    def test_start_false_exits_nonzero(self, monkeypatch, tmp_path):
        # Card b9f08e6f post-cutover isolation: without AYUMI_BROKER_ROOT
        # pointed at a tmp root, the LIVE broker socket makes
        # _resolve_transport('direct') exit 2 before engine.start runs.
        monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
        monkeypatch.delenv(runner.BROKER_SOCKET_ENV, raising=False)
        monkeypatch.setattr(runner, "_canonical_root", lambda: tmp_path)

        class FakeCredMgr:
            def __init__(self, *a, **k):
                pass
            def legacy_env_keys(self):
                return []
            def load(self):
                return {f: "x" for f in runner._REQUIRED_CREDENTIAL_FIELDS}
        monkeypatch.setattr(runner, "CredentialManager", FakeCredMgr)

        roster = {"schema": "demo_roster_v1", "transport": "direct",
                  "strategies": [], "auto_enable_cap": 10}
        monkeypatch.setattr(runner, "_load_roster_config", lambda p: roster)
        monkeypatch.setattr(
            runner, "_build_strategies_roster",
            lambda r: ([object()], ["EURUSD"], 5, None),  # 4-tuple: card 2079fe09 added strategy_timeframes
        )

        engine = MagicMock()
        engine.start.return_value = False
        monkeypatch.setattr(runner, "ForwardTestEngine", MagicMock(return_value=engine))

        rc = runner._run(self._fake_run_args(tmp_path))
        assert rc == 2

    def test_start_true_enters_run_loop(self, monkeypatch, tmp_path):
        # Card b9f08e6f post-cutover isolation: same reason as the sibling
        # test — tmp broker root so the live socket cannot fail transport.
        monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
        monkeypatch.delenv(runner.BROKER_SOCKET_ENV, raising=False)
        monkeypatch.setattr(runner, "_canonical_root", lambda: tmp_path)

        class FakeCredMgr:
            def __init__(self, *a, **k):
                pass
            def legacy_env_keys(self):
                return []
            def load(self):
                return {f: "x" for f in runner._REQUIRED_CREDENTIAL_FIELDS}
        monkeypatch.setattr(runner, "CredentialManager", FakeCredMgr)

        roster = {"schema": "demo_roster_v1", "transport": "direct",
                  "strategies": [], "auto_enable_cap": 10}
        monkeypatch.setattr(runner, "_load_roster_config", lambda p: roster)
        monkeypatch.setattr(
            runner, "_build_strategies_roster",
            lambda r: ([object()], ["EURUSD"], 5, None),  # 4-tuple: card 2079fe09 added strategy_timeframes
        )

        engine = MagicMock()
        engine.start.return_value = True
        # Stop the run loop immediately after entry.
        stop_event = MagicMock()
        stop_event.is_set.side_effect = [True]
        monkeypatch.setattr(runner.threading, "Event", lambda: stop_event)
        monkeypatch.setattr(runner, "ForwardTestEngine", MagicMock(return_value=engine))
        # Card 5e9afde7: the launcher now tears down via the bounded seam;
        # its mechanics (fail-closed hard-exit, hang bound) are covered by
        # tests/unit/forex_bot/test_wave5_rotation_failclosed_exit.py. This
        # test exercises run-loop entry/exit only, under a globally mocked
        # threading.Event that breaks real Thread bookkeeping — so inline the
        # stop call instead of spawning the real teardown worker.
        monkeypatch.setattr(
            runner, "_stop_engine_bounded",
            lambda engine, timeout_s=90.0: engine.stop(),
        )

        rc = runner._run(self._fake_run_args(tmp_path))
        assert rc == 0
        engine.start.assert_called_once()


# ── REWORK r1 (card c95c4d22): cwd-independent store anchoring ───────────


def _write_fixture_store(root: Path) -> None:
    """Write a valid canonical store under <root>/data/.credentials."""
    from adapters.ctrader.credentials import CredentialManager

    (root / "data").mkdir(parents=True, exist_ok=True)
    CredentialManager(
        credentials_path=root / "data" / ".credentials",
        env_path=root / ".env",
    ).save(
        {
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "access_token": "test-access-token",
            "refresh_token": "test-refresh-token",
            "account_id": "123456",
            "trader_login": "test-login",
        }
    )


def test_describe_missing_live_creds_resolves_env_root_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With cwd != repo root, AYUMI_BROKER_ROOT must anchor the store.

    Repro of the live bug: systemd cwd is a service worktree, so the old
    relative ``CredentialStore(".env")`` read <cwd>/data/.credentials
    (absent) and every field reported missing.
    """
    fixture_root = tmp_path / "fixture-root"
    _write_fixture_store(fixture_root)
    empty_cwd = tmp_path / "elsewhere"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(fixture_root))

    engine = _make_engine()
    assert engine._describe_missing_live_creds() == []


def test_describe_missing_live_creds_env_root_empty_store_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anchored to an empty fixture root → all four fields reported missing."""
    fixture_root = tmp_path / "empty-root"
    fixture_root.mkdir()
    empty_cwd = tmp_path / "elsewhere"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(fixture_root))

    engine = _make_engine()
    assert engine._describe_missing_live_creds() == [
        "client_id",
        "client_secret",
        "access_token",
        "account_id",
    ]


def test_canonical_store_default_resolves_repo_root_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the env override the store anchors to the repo root, even
    when the process cwd is elsewhere."""
    empty_cwd = tmp_path / "elsewhere"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    monkeypatch.delenv("AYUMI_BROKER_ROOT", raising=False)

    expected_root = Path(fte.__file__).resolve().parents[4]
    assert fte._canonical_root() == expected_root

    captured: dict = {}

    class SpyStore:
        def __init__(self, env_path, credentials_path=None):
            captured["env_path"] = Path(env_path)
            captured["credentials_path"] = (
                None if credentials_path is None else Path(credentials_path)
            )

    monkeypatch.setattr(fte, "CredentialStore", SpyStore)
    fte._canonical_credential_store()
    assert captured["env_path"] == expected_root / ".env"
    assert captured["credentials_path"] == expected_root / "data" / ".credentials"
