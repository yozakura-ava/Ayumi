"""AME Slice A boot tests — mock-session only (card d758a7e0-d7bd).

SESSION GATE: no test in this file opens a network connection or constructs
a real OpenApiSpotFeed / CredentialStore against repo .env. Live demo verify
is a separately gated step (AME-13 + session gate on account ACCT_SLOT_A).

Test plan (grows with the build):
- m1: import surface, exit-code constants, config/hub/mock construction.
- m2: mock-session boot green, [AME Health] heartbeat, status.json with
  watcher last_poll_timestamp, tick->bar fan with per-symbol containment.
- m3: fail-closed exit-code table (2 human-required vs nonzero transient)
  and mode allowlist {paper, demo}.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import ame_control_plane as acp
import ame_engine as ame
import ame_journal as ajrn
import ame_kill_switch as akill
import ame_market_hub as amh
import ame_session_layer as asl

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)


# ---------------------------------------------------------------------------
# m1 — import + construction surface
# ---------------------------------------------------------------------------


def test_exit_code_contract_constants():
    """REQ AME-10: 2 = human-required; other nonzero = transient; 0 = clean."""
    assert ame.EXIT_OK == 0
    assert ame.EXIT_HUMAN_REQUIRED == 2
    assert ame.EXIT_TRANSIENT == 3
    assert ame.EXIT_UNEXPECTED == 1
    assert len({ame.EXIT_OK, ame.EXIT_UNEXPECTED, ame.EXIT_HUMAN_REQUIRED, ame.EXIT_TRANSIENT}) == 4


def test_mode_allowlist_constant():
    """REQ AME-10: allowlist semantics — exactly {paper, demo}."""
    assert acp.MODE_ALLOWLIST == frozenset({"paper", "demo"})
    assert "live" not in acp.MODE_ALLOWLIST
    assert "" not in acp.MODE_ALLOWLIST


def test_config_construction_and_log_dir():
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo")
    assert cfg.account_id == ACCT_SLOT_A
    assert cfg.mode == "demo"
    assert cfg.account_log_dir.name == str(ACCT_SLOT_A)
    paper = acp.AMEConfig(account_id=1, mode="paper")
    assert paper.mode in acp.MODE_ALLOWLIST


def test_market_hub_construction_and_attach():
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (5, 15))
    hub.attach_symbol("eurusd", (5,))  # normalization: same symbol, idempotent add
    # No exception == scaffold compose-import of frozen BarBuilder works.


def test_session_layer_exception_hierarchy():
    """Exit-code mapping rides on the exception hierarchy (m3 wiring)."""
    for exc in (asl.CredentialError, asl.EndpointViolationError):
        assert issubclass(exc, asl.SessionLayerError)
    assert issubclass(asl.TransientSessionError, asl.SessionLayerError)
    assert issubclass(acp.ConfigError, acp.ControlPlaneError)


def test_mock_session_layer_zero_conflict_boot():
    """Mock backend: session acquired with zero ALREADY_LOGGED_IN events."""
    layer = asl.MockSessionLayer()
    handle = layer.acquire_session()
    assert handle.session_state == "mock"
    assert handle.already_logged_in_count == 0
    assert handle.feed is None  # no real feed is ever constructed in mock path
    layer.shutdown(handle)  # no-op, must not raise




# ---------------------------------------------------------------------------
# m2 — mock-session boot green, [AME Health] heartbeat, status.json, hub fan
# ---------------------------------------------------------------------------


def _make_engine(tmp_path, **overrides):
    cfg_kwargs = dict(
        account_id=ACCT_SLOT_A,
        mode="demo",
        log_dir=tmp_path,
        poll_interval=0.05,
        heartbeat_interval=0.2,
        symbols=("EURUSD",),
        timeframes=(5,),
    )
    cfg_kwargs.update(overrides)
    cfg = acp.AMEConfig(**cfg_kwargs)
    engine = ame.AMEEngine(cfg, session_layer=asl.MockSessionLayer())
    return cfg, engine


def test_mock_boot_green_writes_status_and_heartbeat(tmp_path, caplog):
    """Manifest m2: mock-session boot green + [AME Health] + status.json
    with watcher last_poll_timestamp; ALREADY_LOGGED_IN count 0."""
    caplog.set_level(logging.INFO)
    cfg, engine = _make_engine(tmp_path)
    status_path = cfg.account_log_dir / "status.json"

    assert engine.boot() == ame.EXIT_OK
    assert _wait_until(
        lambda: status_path.exists()
        and bool(json.loads(status_path.read_text())["watcher"]["last_poll_timestamp"])
    ), "watcher poll must produce a status snapshot within deadline"

    assert status_path.exists(), "status.json must exist after mock boot"
    snap = json.loads(status_path.read_text())
    assert snap["schema"] == "ame.status/1"
    assert snap["account_id"] == ACCT_SLOT_A
    assert snap["mode"] == "demo"
    assert snap["session"]["state"] == "mock"
    assert snap["session"]["already_logged_in_count"] == 0
    watcher = snap["watcher"]
    assert watcher["last_poll_timestamp"], "NFR-3: watcher heartbeat must be present"
    assert snap["last_heartbeat"]

    health_lines = [r for r in caplog.records if "[AME Health]" in r.getMessage()]
    assert health_lines, "[AME Health] heartbeat line must be logged"

    engine.shutdown()
    final = json.loads(status_path.read_text())
    assert final["session"]["state"] == "mock"  # last snapshot survives shutdown


def test_control_plane_status_atomic_and_fresh(tmp_path):
    """NFR-3: watcher alive (last_poll_timestamp updates), atomic writes
    leave no *.tmp debris, fresh well under 30s."""
    cfg = acp.AMEConfig(
        account_id=ACCT_SLOT_A, mode="paper",
        log_dir=tmp_path, poll_interval=0.05, heartbeat_interval=0.15,
    )
    status_path = tmp_path / "status.json"
    cp = acp.ControlPlane(cfg, status_path)
    cp.start()
    assert _wait_until(
        lambda: status_path.exists()
        and bool(json.loads(status_path.read_text())["watcher"]["last_poll_timestamp"])
    ), "watcher thread must poll before stop"
    cp.stop()

    assert status_path.exists()
    snap = json.loads(status_path.read_text())
    assert snap["watcher"]["last_poll_timestamp"] is not None
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == [], f"atomic write left debris: {leftovers}"

    # Freshness: last_poll within the last few seconds (ceiling is 30s).
    last_poll = datetime.fromisoformat(snap["watcher"]["last_poll_timestamp"])
    age = datetime.now(timezone.utc) - last_poll
    assert age.total_seconds() < 30.0


def test_hub_tick_to_bar_fan_and_callback():
    """MarketHub: ticks aggregate into bars; bar-close fans out to receivers."""
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (5,))
    closed: list[tuple[str, dict]] = []
    hub.register_bar_callback(lambda key, bar: closed.append((key, bar)))

    t0 = datetime(2026, 11, 3, 14, 4, 59, tzinfo=timezone.utc)
    t1 = datetime(2026, 11, 3, 14, 5, 1, tzinfo=timezone.utc)
    hub.ingest_tick(SimpleNamespace(bid=1.1, ask=1.2, mid=1.15, timestamp=t0), "EURUSD")
    completed = hub.ingest_tick(
        SimpleNamespace(bid=1.1001, ask=1.2001, mid=1.1501, timestamp=t1), "EURUSD"
    )
    assert completed == ["EURUSD:5"]
    assert closed and closed[0][0] == "EURUSD:5"

    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["ticks"] == 2
    assert stats["symbols"]["EURUSD"]["errors"] == 0
    assert stats["bar_counts"]["EURUSD:5"] >= 1


def test_hub_fault_containment_per_symbol():
    """NFR-7: malformed tick on one symbol never halts evaluation on others."""
    hub = amh.MarketHub()
    hub.attach_symbol("EURUSD", (5,))
    hub.attach_symbol("GBPUSD", (5,))

    t0 = datetime(2026, 11, 3, 14, 0, 1, tzinfo=timezone.utc)
    # malformed (no timestamp) — contained, counted
    assert hub.ingest_tick(SimpleNamespace(bid=1.1, ask=1.2), "EURUSD") == []
    # unattached symbol — contained, counted
    assert hub.ingest_tick(
        SimpleNamespace(bid=1.3, ask=1.4, mid=1.35, timestamp=t0), "USDJPY"
    ) == []
    # healthy tick on the other symbol still processes
    ok = hub.ingest_tick(
        SimpleNamespace(bid=1.3, ask=1.4, mid=1.35, timestamp=t0), "GBPUSD"
    )
    assert ok == []  # first tick forms a bar, does not close one
    stats = hub.stats()
    assert stats["symbols"]["EURUSD"]["errors"] >= 1
    assert stats["symbols"]["USDJPY"]["errors"] >= 1
    assert stats["symbols"]["GBPUSD"]["errors"] == 0
    assert stats["symbols"]["GBPUSD"]["ticks"] == 1




# ---------------------------------------------------------------------------
# m3 — fail-closed exit-code contract + mode allowlist (REQ AME-10 / AME-13)
# ---------------------------------------------------------------------------


def _ok_creds(account_id=ACCT_SLOT_A):
    return SimpleNamespace(
        client_id="cid", client_secret="sec", access_token="tok",
        refresh_token="ref", account_id=account_id, trader_login=1, expires_at=None,
    )


def _fake_session_layer(cfg, *, creds=None, feed=None, feed_exc=None,
                        store_exc=None, account_id=ACCT_SLOT_A):
    """Real SessionLayer with injected factories — zero network, zero .env IO."""
    if store_exc is not None:
        def store_factory():
            raise store_exc
    else:
        the_creds = creds if creds is not None else _ok_creds(account_id)
        store_factory = lambda: SimpleNamespace(get=lambda: the_creds)
    lifecycle_factory = lambda store: SimpleNamespace(ensure_valid=lambda: "tok")

    feed_calls = {"count": 0}

    def feed_factory(**kwargs):
        feed_calls["count"] += 1
        if feed_exc is not None:
            raise feed_exc
        assert feed is not None, "feed fixture required for start-path tests"
        return feed

    layer = asl.SessionLayer(
        cfg,
        store_factory=store_factory,
        lifecycle_factory=lifecycle_factory,
        feed_factory=feed_factory,
        connection_manager_factory=lambda: SimpleNamespace(
            register=lambda *a: None, stop=lambda: None
        ),
    )
    layer._feed_calls = feed_calls
    return layer


def test_validate_rejects_missing_typo_and_live_modes():
    """REQ AME-10 allowlist semantics: missing/typo/unlisted/case variants reject."""
    for bad_mode in ("", "demoo", "demo ", "Paper", "DEMO", "live", "production", "real"):
        cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode=bad_mode)
        with pytest.raises(acp.ConfigError):
            acp.validate_ame_config(cfg)


def test_validate_accepts_allowlist_modes_and_rejects_bad_fields():
    assert acp.validate_ame_config(acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo")) is None
    assert acp.validate_ame_config(acp.AMEConfig(account_id=1, mode="paper")) is None
    for account_id in (0, -1, True):
        with pytest.raises(acp.ConfigError):
            acp.validate_ame_config(acp.AMEConfig(account_id=account_id, mode="demo"))
    with pytest.raises(acp.ConfigError):
        acp.validate_ame_config(acp.AMEConfig(account_id=1, mode="demo", poll_interval=0.0))
    with pytest.raises(acp.ConfigError):
        acp.validate_ame_config(acp.AMEConfig(account_id=1, mode="demo", symbols=()))
    with pytest.raises(acp.ConfigError):
        acp.validate_ame_config(acp.AMEConfig(account_id=1, mode="demo", timeframes=(0,)))


def test_engine_boot_bad_mode_maps_exit2(tmp_path):
    cfg, engine = _make_engine(tmp_path, mode="live")
    with pytest.raises(acp.ConfigError):
        engine.boot()
    assert engine._exit_code_for(acp.ConfigError("x")) == ame.EXIT_HUMAN_REQUIRED


def test_unreadable_credentials_exit2_no_half_start(tmp_path):
    """REQ AME-10: unreadable credentials -> exit 2 BEFORE any slot/hub start."""
    cfg = acp.AMEConfig(
        account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path,
        poll_interval=0.05, heartbeat_interval=0.2,
    )
    layer = _fake_session_layer(cfg, store_exc=OSError("no .env"))
    engine = ame.AMEEngine(cfg, session_layer=layer)
    with pytest.raises(asl.CredentialError):
        engine.boot()
    assert engine._exit_code_for(asl.CredentialError("x")) == ame.EXIT_HUMAN_REQUIRED
    assert not (cfg.account_log_dir / "status.json").exists(), (
        "no half-start: status must not exist when boot failed at credentials"
    )


def test_account_mismatch_is_human_required(tmp_path):
    cfg = acp.AMEConfig(account_id=11112222, mode="demo", log_dir=tmp_path)
    layer = _fake_session_layer(cfg, account_id=ACCT_SLOT_A)  # creds for another account
    with pytest.raises(asl.CredentialError):
        layer.acquire_session()


def test_demo_mode_live_host_rejected(tmp_path):
    """AME-13: demo mode against a live endpoint fails closed (exit 2 class)."""
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo",
                        host="live.ctraderapi.com", log_dir=tmp_path)
    layer = _fake_session_layer(cfg)
    with pytest.raises(asl.EndpointViolationError):
        layer.acquire_session()


def test_paper_mode_live_host_rejected(tmp_path):
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="paper",
                        host="live.ctraderapi.com", log_dir=tmp_path)
    layer = _fake_session_layer(cfg)
    with pytest.raises(asl.EndpointViolationError):
        layer.acquire_session()


def test_paper_mode_is_local_no_feed_construction(tmp_path):
    """Paper mode: local bookkeeping session; the feed is never constructed."""
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="paper", log_dir=tmp_path)
    layer = _fake_session_layer(cfg, feed=SimpleNamespace())
    handle = layer.acquire_session()
    assert handle.session_state == "paper-local"
    assert handle.feed is None
    assert layer._feed_calls["count"] == 0


def test_transient_session_in_use_exit3(tmp_path):
    """Council K5: boot-time ALREADY_LOGGED_IN is RETRYABLE (3), not config-fatal (2)."""
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path)
    layer = _fake_session_layer(
        cfg, feed_exc=RuntimeError("auth rejected: ALREADY_LOGGED_IN for account")
    )
    eng = ame.AMEEngine(cfg, session_layer=layer)
    with pytest.raises(asl.TransientSessionError):
        eng.boot()
    assert eng._exit_code_for(asl.TransientSessionError("x")) == ame.EXIT_TRANSIENT


def test_transient_feed_start_false(tmp_path):
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path)
    fake_feed = SimpleNamespace(
        validate_wiring=lambda: None,
        state_manager=SimpleNamespace(),
        start=lambda auto_subscribe: False,
        stop=lambda: None,
    )
    layer = _fake_session_layer(cfg, feed=fake_feed)
    with pytest.raises(asl.TransientSessionError):
        layer.acquire_session()


def test_acquired_session_handle_shape(tmp_path):
    """Demo-mode happy path with fakes: acquired state, zero conflicts."""
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path)
    fake_feed = SimpleNamespace(
        validate_wiring=lambda: None,
        state_manager=SimpleNamespace(),
        start=lambda auto_subscribe: True,
        stop=lambda: None,
    )
    layer = _fake_session_layer(cfg, feed=fake_feed)
    handle = layer.acquire_session()
    assert handle.session_state == "acquired"
    assert handle.already_logged_in_count == 0
    assert handle.host == "demo.ctraderapi.com"
    layer.shutdown(handle)  # best-effort stop of fake feed must not raise


def test_main_bad_mode_exits_2_before_any_session_io(caplog):
    caplog.set_level(logging.ERROR)
    code = ame.main(["--account", str(ACCT_SLOT_A), "--mode", "live"])
    assert code == ame.EXIT_HUMAN_REQUIRED
    assert any("config reject" in r.getMessage() for r in caplog.records)


def test_main_mock_once_boots_clean(tmp_path):
    """--once smoke: mock boot + heartbeat + clean shutdown -> exit 0."""
    code = ame.main([
        "--account", str(ACCT_SLOT_A), "--mode", "demo", "--mock", "--once",
        "--log-dir", str(tmp_path),
        "--poll-interval", "0.05", "--heartbeat-interval", "0.2",
    ])
    assert code == ame.EXIT_OK
    status_path = tmp_path / str(ACCT_SLOT_A) / "status.json"
    assert status_path.exists()
    snap = json.loads(status_path.read_text())
    assert snap["session"]["state"] == "mock"
    assert snap["session"]["already_logged_in_count"] == 0
    assert snap["watcher"]["last_poll_timestamp"]


def test_main_unreadable_credentials_exit2(tmp_path, monkeypatch, caplog):
    """Real SessionLayer path with credentials unresolvable -> exit 2 (human-required).

    F6 (card 279bb0e1): the credential knob is pinned to a .env-less dir so
    the test stays hermetic on ANY checkout — including the live main root,
    whose F4-anchored .env carries REAL credentials (the F6 finding: without
    the knob this boot reached demo.ctraderapi.com account ACCT_SLOT_A)."""
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv(asl.CREDENTIAL_ROOT_ENV, str(tmp_path))  # knob shadows anchored root
    caplog.set_level(logging.ERROR)
    code = ame.main([
        "--account", str(ACCT_SLOT_A), "--mode", "demo", "--once",
        "--log-dir", str(tmp_path),
        "--poll-interval", "0.05", "--heartbeat-interval", "0.2",
    ])
    assert code == ame.EXIT_HUMAN_REQUIRED
    assert not (tmp_path / str(ACCT_SLOT_A) / "status.json").exists(), (
        "no half-start: credentials fail before control-plane start"
    )


# ---------------------------------------------------------------------------
# Slice B m1 — binding fixes F0/F1/F4/F5 (card 4a5adf0f-9be7)
# ---------------------------------------------------------------------------

#: Repo root derived from the ame modules' location — never the CWD.
REPO_ROOT = Path(asl.__file__).resolve().parents[2]


def _wait_until(fn, timeout: float = 2.0, interval: float = 0.02) -> bool:
    """Poll-based wait: deterministic-faster than fixed sleeps."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001 — predicate errors are just not-ready
            pass
        time.sleep(interval)
    return False


def test_f0_zero_repo_writes_under_any_cwd(tmp_path, monkeypatch):
    """F0: the ame mock boot writes ONLY under tmp_path from a hostile CWD.

    Slice A post-merge verification tripped the repo data-guard via the
    CWD-relative engine heartbeat path (forward_test_engine._HEARTBEAT_FILE
    = "data/heartbeat_trading.json"). The ame boot path is now fully
    path-injectable (log_dir/status under tmp) and must produce ZERO writes
    under <repo>/data, <repo>/logs, <repo>/config from any CWD — proven
    with a process-wide write-audit hook.
    """
    monkeypatch.chdir(tmp_path)  # hostile CWD: repo root is NOT the cwd
    guarded = (
        str(REPO_ROOT / "data"),
        str(REPO_ROOT / "logs"),
        str(REPO_ROOT / "config"),
    )
    writes: list[tuple[str, str]] = []

    def _audit(event, args) -> None:
        try:
            if event == "open":
                mode = str(args[1] or "")
                if mode and any(m in mode for m in ("w", "a", "x", "+")):
                    writes.append((event, os.fspath(args[0])))
            elif event == "os.rename":
                writes.append((event, os.fspath(args[1])))
            elif event in ("os.remove", "mkdir", "rmdir", "chmod"):
                writes.append((event, os.fspath(args[0])))
        except (TypeError, ValueError):
            pass  # fd-based or exotic args — not path writes we audit

    sys.addaudithook(_audit)

    cfg, engine = _make_engine(tmp_path)
    status_path = cfg.account_log_dir / "status.json"
    assert engine.boot() == ame.EXIT_OK
    assert _wait_until(lambda: status_path.exists())
    engine.shutdown()

    hits = [w for w in writes if any(w[1].startswith(g) for g in guarded)]
    assert hits == [], f"F0 violation: boot wrote under repo data/logs/config: {hits}"
    assert any(str(tmp_path) in w[1] for w in writes), (
        "self-check: audit hook must observe the tmp status writes"
    )


def test_f1_cli_entry_mock_once_exits_zero(tmp_path):
    """F1 (Rin MEDIUM): `python -m ame_engine --mock --once` exits 0.

    The __main__ guard previously sat above def _setup_logging -> NameError
    exit 1 on every CLI invocation. cwd=tmp_path also proves the CLI boots
    off-repo-root (anchored paths, F4).
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([
        str(REPO_ROOT / "src" / "forex_bot"),
        str(REPO_ROOT / "src"),
        env.get("PYTHONPATH", ""),
    ])
    proc = subprocess.run(
        [sys.executable, "-m", "ame_engine", "--account", str(ACCT_SLOT_A),
         "--mode", "demo", "--mock", "--once",
         "--log-dir", str(tmp_path),
         "--poll-interval", "0.05", "--heartbeat-interval", "0.2"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=25,
    )
    assert proc.returncode == ame.EXIT_OK, (
        f"stdout tail={proc.stdout[-600:]!r} stderr tail={proc.stderr[-600:]!r}"
    )
    snap = json.loads((tmp_path / str(ACCT_SLOT_A) / "status.json").read_text())
    assert snap["session"]["state"] == "mock"
    assert snap["session"]["already_logged_in_count"] == 0


def test_f4_credential_paths_anchored_off_cwd(tmp_path, monkeypatch):
    """F4: credential/token-state paths resolve from the anchored repo root,
    never the CWD; an explicit root override wins. (F6: the anchored-default
    probe clears the credential knob — explicit root still wins over it.)"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(asl.CREDENTIAL_ROOT_ENV, raising=False)
    env_path, token_path = asl.resolve_credential_paths()
    assert env_path == REPO_ROOT / ".env"
    assert token_path == REPO_ROOT / "data" / "token_state.json"
    env2, tok2 = asl.resolve_credential_paths(tmp_path)
    assert env2 == tmp_path / ".env"
    assert tok2 == tmp_path / "data" / "token_state.json"


def test_f4_off_root_missing_credentials_loud_not_silent(tmp_path, monkeypatch):
    """F4: off-root with no anchored .env -> CredentialError (exit-2 class).
    Never a silent advisory skip."""
    monkeypatch.chdir(tmp_path)
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path)
    layer = asl.SessionLayer(cfg, root=tmp_path)  # anchored root has no .env
    with pytest.raises(asl.CredentialError):
        layer.acquire_session()


class _FakeFeed:
    """Minimal feed seam exercising the engine's tick wiring (F5)."""

    def __init__(self):
        self._callback = None

    def on_tick(self, callback):
        self._callback = callback

    def emit(self, tick):
        self._callback(tick)


def test_f5_symbol_less_tick_loud_and_zero_bars(tmp_path, caplog):
    """F5: a tick without a usable .symbol is rejected LOUDLY (error log),
    produces zero bars, and typed ticks still build bars through the same
    wiring."""
    caplog.set_level(logging.ERROR)
    cfg, engine = _make_engine(tmp_path)
    assert engine.boot() == ame.EXIT_OK
    hub = engine._hub

    feed = _FakeFeed()
    ame._wire_feed_to_hub(feed, hub)

    t0 = datetime(2026, 11, 3, 14, 0, 1, tzinfo=timezone.utc)
    feed.emit(SimpleNamespace(bid=1.1, ask=1.2, mid=1.15, timestamp=t0))  # no .symbol
    assert hub.stats()["total_bars"] == 0
    loud = [r for r in caplog.records if "symbol-less tick" in r.getMessage()]
    assert loud, "F5: symbol-less tick must log a loud error, not drop silently"

    feed.emit(SimpleNamespace(symbol="EURUSD", bid=1.1000, ask=1.2000, mid=1.1500,
                              timestamp=datetime(2026, 11, 3, 14, 4, 59, tzinfo=timezone.utc)))
    feed.emit(SimpleNamespace(symbol="EURUSD", bid=1.1001, ask=1.2001, mid=1.1501,
                              timestamp=datetime(2026, 11, 3, 14, 5, 1, tzinfo=timezone.utc)))
    assert hub.stats()["bar_counts"].get("EURUSD:5", 0) >= 1

    engine.shutdown()


# ---------------------------------------------------------------------------
# Slice C m1 — F6 binding fix (card 279bb0e1): hermetic credential resolution
# ---------------------------------------------------------------------------


def test_f6_credential_knob_beats_anchored_root(tmp_path, monkeypatch):
    """F6: the knob redirects credential resolution even when the anchored
    root carries a REAL .env — real credentials cannot shadow the knob."""
    knob_dir = tmp_path / "credroot"
    knob_dir.mkdir()  # deliberately .env-less
    monkeypatch.setenv(asl.CREDENTIAL_ROOT_ENV, str(knob_dir))

    env_path, token_path = asl.resolve_credential_paths()
    assert env_path == knob_dir / ".env"
    assert token_path == knob_dir / "data" / "token_state.json"
    assert env_path != REPO_ROOT / ".env", "knob must shadow the anchored root"

    # Default-root SessionLayer resolves through the knob -> CredentialError
    # (never a real-credential load), before any network is possible.
    cfg = acp.AMEConfig(account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path)
    with pytest.raises(asl.CredentialError):
        asl.SessionLayer(cfg).acquire_session()

    # Explicit root still wins over the knob (deliberate test anchor, F4).
    env2, tok2 = asl.resolve_credential_paths(tmp_path / "explicit")
    assert env2 == tmp_path / "explicit" / ".env"


def test_f6_no_subprocess_reaches_real_creds_or_network(tmp_path, monkeypatch):
    """F6 guard: from ANY root, a test subprocess with the knob set can
    neither read real credentials nor touch the network.

    The child resolves its credential paths (must land INSIDE the knob dir —
    proving the F4-anchored .env is shadowed whatever the checkout carries),
    attempts a real SessionLayer acquisition (must fail CredentialError),
    and runs under a socket-audit hook that records ANY socket event.
    """
    knob_dir = tmp_path / "credroot"
    knob_dir.mkdir()
    script = tmp_path / "f6_guard_child.py"
    script.write_text(
        "\n".join(
            [
                "import json, sys",
                "sys.path.insert(0, sys.argv[2])  # src/forex_bot",
                "sys.path.insert(0, sys.argv[3])  # src",
                "import ame_session_layer as asl",
                "import ame_control_plane as acp",
                "",
                "knob = sys.argv[1]",
                "env_path, token_path = asl.resolve_credential_paths()",
                "assert str(env_path).startswith(knob), f'cred path escaped knob: {env_path}'",
                "assert str(token_path).startswith(knob), f'token path escaped knob: {token_path}'",
                "",
                "net_events = []",
                "def _audit(event, args):",
                "    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.bind'):",
                "        net_events.append(event)",
                "sys.addaudithook(_audit)",
                "",
                f"cfg = acp.AMEConfig(account_id={ACCT_SLOT_A}, mode='demo')",
                "try:",
                "    asl.SessionLayer(cfg).acquire_session()",
                "except asl.CredentialError:",
                "    pass",
                "else:",
                "    print(json.dumps({'error': 'acquire_session unexpectedly succeeded'}))",
                "    raise SystemExit(1)",
                "assert not net_events, f'network events during credential-fail boot: {net_events}'",
                "print(json.dumps({'env_path': str(env_path), 'token_path': str(token_path),",
                "                  'network_events': net_events}))",
                "print('F6-GUARD-PASS')",
            ]
        )
    )
    env = dict(os.environ)
    env[asl.CREDENTIAL_ROOT_ENV] = str(knob_dir)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT / "src" / "forex_bot"), str(REPO_ROOT / "src"),
         env.get("PYTHONPATH", "")]
    )
    proc = subprocess.run(
        [sys.executable, str(script), str(knob_dir),
         str(REPO_ROOT / "src" / "forex_bot"), str(REPO_ROOT / "src")],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=25,
    )
    assert proc.returncode == 0, (
        f"stdout tail={proc.stdout[-600:]!r} stderr tail={proc.stderr[-600:]!r}"
    )
    assert "F6-GUARD-PASS" in proc.stdout
    payload = json.loads(proc.stdout.strip().splitlines()[0])
    assert payload["network_events"] == []
    assert payload["env_path"].startswith(str(knob_dir))
    assert payload["token_path"].startswith(str(knob_dir))


def test_mock_boot_snapshot_carries_risk_surfaces(tmp_path):
    """Slice C: mock boot status.json exposes caps_usage + kill_state.

    REQ AME-5/6/15 surfaces (placeholders since Slice A are now real):
    caps_usage carries the canonical caps + promo telemetry + the
    reconciliation state; kill_state is the posture-A status dict.
    """
    cfg, engine = _make_engine(tmp_path)
    assert engine.boot() == ame.EXIT_OK
    status_path = cfg.account_log_dir / "status.json"
    assert _wait_until(lambda: status_path.exists())
    snap = json.loads(status_path.read_text())
    caps = snap["caps_usage"]
    assert caps["trades_cap"] == 4
    assert caps["concurrent_cap"] == 2
    assert caps["risk_per_trade_cap"] == 0.005
    assert caps["initial_balance"] == 10000.0  # FTMO reference default
    assert "promo" in caps and "reconciliation" in caps
    assert caps["ftmo_reporting_boundary"].startswith("00:00 CE(S)T")
    kill_state = snap["kill_state"]
    assert kill_state["latched"] is False
    assert kill_state["schema"] == "ame.killstate/1"
    engine.shutdown()


def test_clear_kill_switch_cli_is_human_only(tmp_path, caplog):
    """REQ AME-6: --clear-kill-switch is a journaled human action.

    A latched state file clears ONLY via the explicit CLI (exits before any
    session layer exists); the clear lands in the decisions journal and the
    persisted state is unlatched afterwards.
    """
    caplog.set_level(logging.WARNING)
    account_dir = tmp_path / str(ACCT_SLOT_A)
    kill = akill.KillSwitch(account_dir / "kill_state.json")
    kill.load()
    for _ in range(akill.LATCH_CONSECUTIVE_REJECTIONS):
        kill.note_rejection()
    assert kill.latched

    code = ame.main([
        "--account", str(ACCT_SLOT_A), "--mode", "demo",
        "--log-dir", str(tmp_path), "--clear-kill-switch",
    ])
    assert code == ame.EXIT_OK

    reloaded = akill.KillSwitch(account_dir / "kill_state.json")
    status = reloaded.load()
    assert status["latched"] is False
    rows = [json.loads(line) for line in
            (account_dir / "decisions.jsonl").read_text().splitlines() if line]
    clears = [r for r in rows if r.get("decision") == "kill_switch_clear"]
    assert clears, "clear must be journaled (REQ AME-6)"
    assert clears[0]["strategy_id"] == "system:kill-switch"


# ---------------------------------------------------------------------------
# liveness watchdog — card 86bb9b86 (re-specced to the REAL live surfaces)
# Heartbeat file = data/heartbeat_trading.json (~5s beat, written by the
# legacy forward-test engine); status freshness = watcher.last_poll_timestamp.
# The spec-draft's demo_judge.py surface never existed. Mock-first: every
# watchdog below reads tmp_path fixtures only — never the production
# heartbeat file (F0 conftest isolation stays intact).
# ---------------------------------------------------------------------------


def _write_heartbeat(path, age_s: float = 0.0) -> None:
    """One heartbeat-file fixture matching the real writer's shape."""
    beat = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    path.write_text(json.dumps(
        {"last_beat": beat.isoformat(), "pid": 34400,
         "engine_running": True, "ticks_received": 1}
    ))


def _journal_rows(journal_dir) -> list[dict]:
    rej = journal_dir / "rejections.jsonl"
    if not rej.exists():
        return []
    return [json.loads(line) for line in rej.read_text().splitlines() if line]


def test_watchdog_fresh_heartbeat_no_alarm(tmp_path, caplog):
    """Fresh ~5s beat -> verdict fresh, no alarm, no journal row."""
    caplog.set_level(logging.INFO)
    hb = tmp_path / "heartbeat_trading.json"
    _write_heartbeat(hb, age_s=1.0)
    wd = acp.HeartbeatWatchdog(heartbeat_path=hb, journal_bus=ajrn.JournalBus(tmp_path))
    verdict = wd.check_once()
    assert verdict["alarmed"] is False
    assert verdict["heartbeat"]["stale"] is False
    assert verdict["heartbeat"]["age_s"] is not None and verdict["heartbeat"]["age_s"] < 30.0
    assert not [r for r in caplog.records if "LIVENESS ALARM" in r.getMessage()]
    assert _journal_rows(tmp_path) == []


def test_watchdog_stale_heartbeat_raises_visible_journaled_alarm(tmp_path, caplog):
    """AC 2: stale beat -> VISIBLE ERROR alarm + journaled row with strategy id."""
    caplog.set_level(logging.INFO)
    hb = tmp_path / "heartbeat_trading.json"
    _write_heartbeat(hb, age_s=20.0)  # > 15s stale_after (3 missed ~5s beats)
    wd = acp.HeartbeatWatchdog(heartbeat_path=hb, journal_bus=ajrn.JournalBus(tmp_path))
    verdict = wd.check_once()
    assert verdict["alarmed"] is True
    assert verdict["heartbeat"]["stale"] is True
    assert verdict["heartbeat"]["age_s"] >= 15.0
    alarms = [r for r in caplog.records
              if "LIVENESS ALARM" in r.getMessage() and r.levelno == logging.ERROR]
    assert alarms, "stale heartbeat must raise a VISIBLE ERROR alarm, not silence"
    rows = _journal_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "liveness_alarm"
    assert row["gate"] == "liveness_watchdog"
    assert row["strategy_id"] == acp.LIVENESS_WATCHDOG_ACTOR == "system:liveness-watchdog"
    assert row["symbol"] == ajrn.ACCOUNT_SYMBOL == "(account)"
    assert row["tf"] == 0
    assert "stale" in row["reason"]


def test_watchdog_missing_and_corrupt_heartbeat_are_stale(tmp_path, caplog):
    """Missing / corrupt heartbeat files fail VISIBLE (fail-visible posture)."""
    caplog.set_level(logging.INFO)
    wd_missing = acp.HeartbeatWatchdog(
        heartbeat_path=tmp_path / "absent.json", journal_bus=ajrn.JournalBus(tmp_path))
    v1 = wd_missing.check_once()
    assert v1["alarmed"] is True and "unreadable" in v1["heartbeat"]["detail"]
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json")
    wd_corrupt = acp.HeartbeatWatchdog(
        heartbeat_path=corrupt, journal_bus=ajrn.JournalBus(tmp_path))
    v2 = wd_corrupt.check_once()
    assert v2["alarmed"] is True and v2["heartbeat"]["stale"] is True
    alarms = [r for r in caplog.records if "LIVENESS ALARM" in r.getMessage()]
    assert len(alarms) == 2  # one alarm per episode (missing, corrupt)
    assert len(_journal_rows(tmp_path)) == 2


def test_watchdog_alarm_latches_per_episode_and_re_arms(tmp_path):
    """One journal row per staleness episode; recovery re-arms the alarm."""
    hb = tmp_path / "heartbeat_trading.json"
    _write_heartbeat(hb, age_s=20.0)
    wd = acp.HeartbeatWatchdog(heartbeat_path=hb, journal_bus=ajrn.JournalBus(tmp_path))
    assert wd.check_once()["alarmed"] is True
    assert wd.check_once()["alarmed"] is True  # still stale: latched, no new row
    _write_heartbeat(hb, age_s=0.0)            # recovery
    assert wd.check_once()["alarmed"] is False
    _write_heartbeat(hb, age_s=20.0)           # new episode
    assert wd.check_once()["alarmed"] is True
    assert len(_journal_rows(tmp_path)) == 2   # exactly one row per episode


def test_watchdog_status_surface_freshness(tmp_path):
    """status.json watcher.last_poll_timestamp is a first-class surface."""
    hb = tmp_path / "heartbeat_trading.json"
    _write_heartbeat(hb, age_s=1.0)
    status_path = tmp_path / "status.json"
    status_path.write_text(json.dumps(
        {"watcher": {"last_poll_timestamp": datetime.now(timezone.utc).isoformat()}}))
    wd = acp.HeartbeatWatchdog(
        heartbeat_path=hb, status_path=status_path,
        journal_bus=ajrn.JournalBus(tmp_path))
    assert wd.check_once()["alarmed"] is False
    status_path.write_text(json.dumps({"watcher": {
        "last_poll_timestamp":
            (datetime.now(timezone.utc) - timedelta(seconds=40)).isoformat()}}))
    v = wd.check_once()
    assert v["alarmed"] is True and v["status"]["stale"] is True
    status_path.write_text(json.dumps({"watcher": {}}))  # missing key
    assert wd.check_once()["status"]["stale"] is True
    status_path.unlink()                                 # missing file
    assert wd.check_once()["status"]["stale"] is True


def test_watchdog_visible_alarm_without_journal_bus(tmp_path, caplog):
    """journal_bus=None never mutes the alarm — visibility is unconditional."""
    caplog.set_level(logging.INFO)
    hb = tmp_path / "heartbeat_trading.json"
    _write_heartbeat(hb, age_s=20.0)
    wd = acp.HeartbeatWatchdog(heartbeat_path=hb, journal_bus=None)
    assert wd.check_once()["alarmed"] is True
    assert [r for r in caplog.records if "LIVENESS ALARM" in r.getMessage()]


def test_watchdog_defaults_meet_nfr3_deadline():
    """Default thresholds+poll bound detection well inside 30s (NFR-3)."""
    deadline = acp.HEARTBEAT_STALE_AFTER_SECONDS + acp.WATCHDOG_POLL_SECONDS
    assert deadline <= acp.WATCHDOG_DETECT_DEADLINE_SECONDS
    assert deadline < 30.0
    assert acp.HEARTBEAT_STALE_AFTER_SECONDS >= 3 * 5.0   # 3x the real ~5s beat
    assert acp.STATUS_STALE_AFTER_SECONDS >= 1.5 * 10.0   # 1.5x snapshot cadence


def test_watchdog_default_heartbeat_path_is_real_surface():
    """Default path anchors to the repo's real heartbeat file (never CWD)."""
    repo_root = Path(__file__).resolve().parents[1]
    assert acp.DEFAULT_HEARTBEAT_PATH == repo_root / "data" / "heartbeat_trading.json"
    assert acp.DEFAULT_HEARTBEAT_PATH.name == "heartbeat_trading.json"


def test_watchdog_thread_surfaces_alarm_within_deadline(tmp_path, caplog):
    """Thread loop alarms within scaled stale_after + poll (NFR-3 shape)."""
    caplog.set_level(logging.INFO)
    hb = tmp_path / "heartbeat_trading.json"
    _write_heartbeat(hb, age_s=0.0)
    wd = acp.HeartbeatWatchdog(
        heartbeat_path=hb, journal_bus=ajrn.JournalBus(tmp_path),
        stale_after=0.2, poll_interval=0.05)
    wd.start()
    try:
        fired = _wait_until(lambda: _journal_rows(tmp_path), timeout=2.0)
    finally:
        wd.stop()
    assert fired, "watchdog thread must alarm within the scaled deadline"
    assert wd.detect_deadline_seconds == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# AME-R4 engine watchdog wiring (card a4534180, Stage 1): boot composes +
# starts the watchdog on the LIVE journal bus; every exit path stops it; a
# forced-stale heartbeat surfaces the visible ERROR + journaled row within
# the NFR-3 deadline on TRUE production defaults.
# ---------------------------------------------------------------------------


def test_engine_boot_composes_watchdog_on_live_journal_bus(tmp_path):
    """Wiring 1/3: boot() composes HeartbeatWatchdog against the real
    surfaces (DEFAULT_HEARTBEAT_PATH + this account's status.json) with the
    LIVE journal bus and starts it; shutdown() stops it (clean exit path)."""
    cfg, engine = _make_engine(tmp_path)
    try:
        assert engine.boot() == ame.EXIT_OK
        wd = engine._watchdog
        assert wd is not None, "boot must compose the liveness watchdog"
        assert isinstance(wd, acp.HeartbeatWatchdog)
        assert wd._heartbeat_path is None, (
            "card 9a754fc7: AME engine never writes the legacy "
            "heartbeat_trading.json — wiring it latches a permanent alarm; "
            "the AME watchdog must run status-only"
        )
        assert wd._status_path == cfg.account_log_dir / "status.json"
        assert wd._journal_bus is not None, (
            "production wiring must carry the LIVE journal bus — bus=None is "
            "a test-only shape; alarms must land in rejections.jsonl"
        )
        assert wd._thread is not None and wd._thread.is_alive(), (
            "watchdog poll thread must be running while the engine serves"
        )
    finally:
        engine.shutdown()
    wd = engine._watchdog
    assert wd._thread is None or not wd._thread.is_alive(), (
        "shutdown() must stop the watchdog (clean exit path)"
    )


def test_run_faulted_boot_stops_started_watchdog(tmp_path):
    """Wiring 2/3 (faulted exit path): a boot fault raised AFTER the
    watchdog started must still stop it before run() returns."""
    cfg = acp.AMEConfig(
        account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path,
        poll_interval=0.05, heartbeat_interval=0.2,
        symbols=("EURUSD",), timeframes=(5,),
    )

    def _explode(**_kw):
        raise RuntimeError("gateway fault after watchdog start")

    engine = ame.AMEEngine(
        cfg,
        session_layer=asl.MockSessionLayer(),
        gateway=SimpleNamespace(
            start_reconciliation=_explode,
            stop_reconciliation=lambda: None,
            reconciliation_snapshot=lambda: {},
        ),
        risk_authority=SimpleNamespace(
            caps_usage=lambda: None,
            update_slots=lambda slots: None,
            seed_from_deals=lambda deals: None,
        ),
    )
    code = engine.run()
    assert code == ame.EXIT_UNEXPECTED
    wd = engine._watchdog
    assert wd is not None, "watchdog must have been started before the fault"
    assert wd._thread is None or not wd._thread.is_alive(), (
        "faulted exit path must stop the started watchdog (no leaked thread)"
    )


def test_wired_engine_forced_stale_visible_error_and_row_within_deadline(tmp_path, caplog):
    """Wiring 3/3 (end-to-end, TRUE defaults): with the wired loop running,
    a forced-stale heartbeat produces the visible ERROR log AND the
    journaled row within detect_deadline_seconds (stale_after 15 + poll 5
    = 20s < NFR-3 30s). No scaled-down thresholds: this proves the bound."""
    caplog.set_level(logging.INFO)
    cfg, engine0 = _make_engine(tmp_path)
    hb = tmp_path / "heartbeat_trading.json"
    journal_dir = cfg.account_log_dir  # the engine's own live journal dir
    wd = acp.HeartbeatWatchdog(
        heartbeat_path=hb,
        status_path=cfg.account_log_dir / "status.json",
        journal_bus=ajrn.JournalBus(journal_dir),
    )
    engine = ame.AMEEngine(cfg, session_layer=asl.MockSessionLayer(), watchdog=wd)
    assert wd.detect_deadline_seconds == pytest.approx(20.0)
    _write_heartbeat(hb, age_s=0.0)  # fresh at boot
    try:
        assert engine.boot() == ame.EXIT_OK
        # One full poll cycle with fresh surfaces: no alarm may fire.
        time.sleep(wd._poll_interval + 0.5)
        assert _journal_rows(journal_dir) == [], "fresh surfaces must not alarm"
        # Force stale: backdate the heartbeat past stale_after.
        stale_at = time.monotonic()
        _write_heartbeat(hb, age_s=acp.HEARTBEAT_STALE_AFTER_SECONDS + 1.0)
        surfaced = _wait_until(
            lambda: _journal_rows(journal_dir),
            timeout=wd.detect_deadline_seconds + 5.0,  # wait budget > contract bound
        )
        elapsed = time.monotonic() - stale_at
    finally:
        engine.shutdown()
    assert surfaced, "forced-stale heartbeat must surface the alarm"
    alarm_rows = [r for r in _journal_rows(journal_dir)
                  if r.get("kind") == "liveness_alarm"]
    assert alarm_rows, "alarm must be journaled as a rejections.jsonl row"
    row = alarm_rows[0]
    assert row["gate"] == "liveness_watchdog"
    assert row["severity"] == "P1"
    assert row["strategy_id"] == acp.LIVENESS_WATCHDOG_ACTOR
    assert row["symbol"] == ajrn.ACCOUNT_SYMBOL
    errors = [r for r in caplog.records
              if r.levelno == logging.ERROR and "LIVENESS ALARM" in r.getMessage()]
    assert errors, "alarm must be VISIBLE (ERROR-level log line)"
    assert elapsed <= wd.detect_deadline_seconds, (
        f"alarm surfaced {elapsed:.1f}s after forced staleness; contract "
        f"bound is detect_deadline_seconds={wd.detect_deadline_seconds}s"
    )


# ---------------------------------------------------------------------------
# card 9a754fc7 — liveness alarm spam + false-zero health counters:
#   * watchdog must run STATUS-ONLY when wired without a heartbeat surface
#     (the AME engine never writes data/heartbeat_trading.json);
#   * [AME Health] ticks/bars must read the LIVE state provider, not the
#     boot-time cached _engine_state.
# ---------------------------------------------------------------------------

def _write_status(path, age_s: float = 0.0) -> None:
    """One status.json fixture matching ControlPlane.write_status's shape."""
    poll = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    path.write_text(json.dumps(
        {"schema": "ame.status/1", "watcher": {"last_poll_timestamp": poll.isoformat()}}
    ))


def test_watchdog_status_only_fresh_status_no_alarm(tmp_path, caplog):
    """heartbeat_path=None skips the heartbeat surface: fresh status.json
    alone must produce no alarm (the AME production wiring shape)."""
    caplog.set_level(logging.INFO)
    st = tmp_path / "status.json"
    _write_status(st, age_s=1.0)
    wd = acp.HeartbeatWatchdog(
        heartbeat_path=None, status_path=st, journal_bus=ajrn.JournalBus(tmp_path))
    verdict = wd.check_once()
    assert verdict["heartbeat"] is None, "no heartbeat surface -> no heartbeat verdict"
    assert verdict["status"]["stale"] is False
    assert verdict["alarmed"] is False
    assert not [r for r in caplog.records if "LIVENESS ALARM" in r.getMessage()]
    assert _journal_rows(tmp_path) == []


def test_watchdog_status_only_stale_status_raises_alarm(tmp_path, caplog):
    """Status-only watchdog still fails VISIBLE when status.json goes stale."""
    caplog.set_level(logging.INFO)
    st = tmp_path / "status.json"
    _write_status(st, age_s=acp.STATUS_STALE_AFTER_SECONDS + 1.0)
    wd = acp.HeartbeatWatchdog(
        heartbeat_path=None, status_path=st, journal_bus=ajrn.JournalBus(tmp_path))
    verdict = wd.check_once()
    assert verdict["alarmed"] is True
    assert verdict["status"]["stale"] is True
    alarms = [r for r in caplog.records
              if "LIVENESS ALARM" in r.getMessage() and r.levelno == logging.ERROR]
    assert alarms, "stale status must raise a VISIBLE ERROR alarm"
    rows = _journal_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["kind"] == "liveness_alarm"


def test_watchdog_heartbeat_path_none_means_no_surface_not_default(tmp_path):
    """Regression: heartbeat_path=None must NOT fall back to
    DEFAULT_HEARTBEAT_PATH (card 9a754fc7 — that silent fallback is what
    latched the permanent alarm)."""
    wd = acp.HeartbeatWatchdog(heartbeat_path=None)
    assert wd._heartbeat_path is None


def test_health_line_reads_live_state_provider(tmp_path, caplog):
    """Card 9a754fc7 defect 2: [AME Health] counters must come from the
    LIVE state provider (hub stats), not the boot-time cached
    _engine_state that still reads ticks=0/bars=0."""
    caplog.set_level(logging.INFO)
    cfg = acp.AMEConfig(
        account_id=ACCT_SLOT_A, mode="demo", log_dir=tmp_path,
        poll_interval=0.05, heartbeat_interval=0.2,
        symbols=("EURUSD",), timeframes=(5,),
    )
    live_state = {
        "session": {"state": "acquired"},
        "market": {"symbols": {"EURUSD": {"ticks": 39091, "errors": 0}},
                   "total_bars": 165},
        "slots": {f"s{i}": {} for i in range(6)},
    }
    cp = acp.ControlPlane(cfg, tmp_path / "status.json",
                          state_provider=lambda: dict(live_state))
    # Simulate the boot-time cache being frozen at zeros (the defect state).
    cp.update_engine_state({"session": {"state": "acquired"}, "market": {}, "slots": {}})
    cp._log_health_line()
    lines = [r.getMessage() for r in caplog.records if "[AME Health]" in r.getMessage()]
    assert lines, "[AME Health] line must be logged"
    assert "ticks=39091" in lines[-1], (
        f"health line must reflect LIVE hub counters, got: {lines[-1]}"
    )
    assert "bars=165" in lines[-1]
    assert "slots=6" in lines[-1]
