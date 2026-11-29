"""Card 5f367c7c C3 — demo-roster entry gates (lock, transport seam, roster).

Targeted unit tests for the run_wave5_paper_demo entry extensions:
transport seam fail-loud in BOTH directions (no silent fallback),
pid_guard duplicate-start refusal, roster config validation + auto-enable
cap, family builders against the REAL Wednesday config, legacy builder
compatibility. No network, no credentials, no writes under repo data/.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src" / "forex_bot"), str(REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_wave5_paper_demo as runner  # noqa: E402

REAL_ROSTER = REPO_ROOT / "config" / "engines" / "ACCT_SLOT_A" / "demo-roster.yaml"


# ── args + canonical root ────────────────────────────────────────────────────


def test_parse_args_defaults():
    args = runner._parse_args([])
    assert args.config == runner.DEFAULT_ROSTER_CONFIG
    assert args.transport == "auto"
    assert args.legacy is False
    assert args.dry_run is False


def test_parse_args_rejects_unknown_transport():
    with pytest.raises(SystemExit) as ei:
        runner._parse_args(["--transport", "ssh"])
    assert ei.value.code == 2  # argparse fail-closed


def test_canonical_root_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
    assert runner._canonical_root() == tmp_path
    monkeypatch.delenv("AYUMI_BROKER_ROOT", raising=False)
    assert runner._canonical_root() == runner.REPO


# ── roster config validation ────────────────────────────────────────────────


def test_real_wednesday_roster_loads():
    cfg = runner._load_roster_config(REAL_ROSTER)
    assert cfg["schema"] == "demo_roster_v1"
    assert len(cfg["strategies"]) == 11
    assert cfg["auto_enable_cap"] == 11
    # CB1 cutover live truth (config commit 82327164, Ava HR46): the parked
    # roster pins transport: broker. Card 36c4ef2d — the assertion still
    # expected the pre-cutover "direct" and went red on every full run.
    assert cfg["transport"] == "broker"
    assert cfg["bar_period_minutes"] == 5
    entry = cfg["strategies"][-1]
    assert entry["candidate_id"] == "dc-rsi-htf-m15-dc26-htf80"
    assert entry["family"] == "donchian_rsi_htf_grid_v7"
    assert entry["symbol"] == "XAUUSD"
    assert entry["tf"] == "M15"
    assert entry["params"] == {"donchian_period": 26, "htf_ema_period": 80}
    assert entry["enabled"] is True


def test_roster_config_missing_fails_closed(tmp_path):
    with pytest.raises(SystemExit) as ei:
        runner._load_roster_config(tmp_path / "absent.yaml")
    assert ei.value.code == 2


def test_roster_config_bad_schema_fails_closed(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("schema: something_else\nstrategies: []\n")
    with pytest.raises(SystemExit) as ei:
        runner._load_roster_config(p)
    assert ei.value.code == 2


def test_roster_config_non_demo_host_fails_closed(tmp_path, capsys):
    p = tmp_path / "live.yaml"
    p.write_text(
        "schema: demo_roster_v1\nopenapi_host: live.ctraderapi.com\n"
        "strategies: []\n"
    )
    with pytest.raises(SystemExit) as ei:
        runner._load_roster_config(p)
    assert ei.value.code == 2
    assert "non-demo" in capsys.readouterr().out


def test_roster_config_demo_host_explicit_ok(tmp_path):
    p = tmp_path / "demo.yaml"
    p.write_text(
        "schema: demo_roster_v1\nopenapi_host: demo.ctraderapi.com\n"
        "strategies: []\n"
    )
    assert runner._load_roster_config(p)["openapi_host"] == "demo.ctraderapi.com"


# ── roster build (real config input) ────────────────────────────────────────


def test_build_strategies_roster_real_config():
    cfg = runner._load_roster_config(REAL_ROSTER)
    strategies, symbols, bar, tf_map = runner._build_strategies_roster(cfg)
    assert len(strategies) == 11
    assert symbols == ["USDJPY", "GBPUSD", "EURUSD", "XAUUSD"]
    assert bar == 5
    assert all(s.name.endswith("[demo-roster]") for s in strategies)
    kinds = {type(s._inner).__name__ for s in strategies}
    assert kinds == {
        "KillzoneAdxConfluenceStrategy",
        "DonchianRsiRegimeStrategy",
        "DonchianRsiHtfAlignedStrategy",
    }
    # M15 HTF entry rides the engine per-strategy timeframe map
    assert tf_map == {"dc-rsi-htf-m15-dc26-htf80 [demo-roster]": 15}
    htf = [s for s in strategies if type(s._inner).__name__ == "DonchianRsiHtfAlignedStrategy"]
    assert htf[0]._inner.donchian_period == 26
    assert htf[0]._inner.htf_ema_period == 80


def test_cap_truncates_auto_enabled_set():
    cfg = runner._load_roster_config(REAL_ROSTER)
    cfg["auto_enable_cap"] = 3
    strategies, symbols, _, _ = runner._build_strategies_roster(cfg)
    assert len(strategies) == 3
    # family-first order preserved: first 3 roster entries are
    # usdjpy kz-adx, usdjpy dc-rsi, gbpusd kz-adx
    assert symbols == ["USDJPY", "GBPUSD"]


def test_cap_invalid_fails_closed():
    cfg = runner._load_roster_config(REAL_ROSTER)
    for bad in (0, -2, "x"):
        cfg["auto_enable_cap"] = bad
        with pytest.raises(SystemExit) as ei:
            runner._build_strategies_roster(cfg)
        assert ei.value.code == 2


def test_unknown_family_fails_closed(capsys):
    cfg = {
        "strategies": [
            {
                "candidate_id": "mystery-m5-usdjpy-01",
                "family": "martingale_v9",
                "symbol": "USDJPY",
                "tf": "M5",
                "params": {},
                "enabled": True,
            }
        ],
        "bar_period_minutes": 5,
    }
    with pytest.raises(SystemExit) as ei:
        runner._build_strategies_roster(cfg)
    assert ei.value.code == 2
    assert "unknown family" in capsys.readouterr().out


def test_tf_mismatch_fails_closed(capsys):
    cfg = {
        "bar_period_minutes": 5,
        "strategies": [
            {
                "candidate_id": "kz-adx-m3-usdjpy-01",
                "family": "killzone_adx_grid_v5",
                "symbol": "USDJPY",
                "tf": "M3",
                "params": {"adx_threshold": 20.0},
                "enabled": True,
            }
        ],
    }
    with pytest.raises(SystemExit) as ei:
        runner._build_strategies_roster(cfg)
    assert ei.value.code == 2
    assert "not whitelisted" in capsys.readouterr().out


def test_tf_incompatible_bar_period_fails_closed(capsys):
    cfg = {
        "bar_period_minutes": 60,
        "strategies": [
            {
                "candidate_id": "kz-adx-m15-usdjpy-01",
                "family": "killzone_adx_grid_v5",
                "symbol": "USDJPY",
                "tf": "M15",
                "params": {"adx_threshold": 20.0},
                "enabled": True,
            }
        ],
    }
    with pytest.raises(SystemExit) as ei:
        runner._build_strategies_roster(cfg)
    assert ei.value.code == 2
    assert "incompatible" in capsys.readouterr().out


def test_dc_rsi_htf_missing_params_fails_closed(capsys):
    cfg = {
        "bar_period_minutes": 5,
        "strategies": [
            {
                "candidate_id": "dc-rsi-htf-m15-x01",
                "family": "donchian_rsi_htf_grid_v7",
                "symbol": "XAUUSD",
                "tf": "M15",
                "params": {"donchian_period": 26},
                "enabled": True,
            }
        ],
    }
    with pytest.raises(SystemExit) as ei:
        runner._build_strategies_roster(cfg)
    assert ei.value.code == 2
    assert "dc-rsi-htf requires" in capsys.readouterr().out


# ── transport seam (fail loud both directions, no silent fallback) ──────────


def test_broker_glue_present_allows_broker():
    """CB3 (card b9f08e6f): glue importable → broker branch is a capability
    check that ALLOWS broker transport (no silent fallback to direct)."""
    assert runner._resolve_transport("broker", {}) == "broker"


def test_broker_via_config_auto_allows_broker():
    """CB3 (card b9f08e6f): config transport=broker via auto resolves to
    broker when the glue is importable."""
    assert runner._resolve_transport("auto", {"transport": "broker"}) == "broker"


def test_direct_clean_returns_direct(monkeypatch, tmp_path):
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
    monkeypatch.delenv(runner.BROKER_SOCKET_ENV, raising=False)
    assert runner._resolve_transport("direct", {}) == "direct"
    assert runner._resolve_transport("auto", {"transport": "direct"}) == "direct"


def test_direct_with_config_socket_fails_loud_post_cutover(capsys):
    cfg = {"broker_socket": "/tmp/ctrader-broker.sock"}
    with pytest.raises(SystemExit) as ei:
        runner._resolve_transport("direct", cfg)
    assert ei.value.code == 2
    assert "post-cutover" in capsys.readouterr().out


def test_direct_with_env_socket_fails_loud(monkeypatch, capsys):
    monkeypatch.setenv(runner.BROKER_SOCKET_ENV, "/tmp/from-env.sock")
    with pytest.raises(SystemExit) as ei:
        runner._resolve_transport("direct", {})
    assert ei.value.code == 2
    assert "post-cutover" in capsys.readouterr().out


def test_direct_with_live_socket_file_fails_loud(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
    monkeypatch.delenv(runner.BROKER_SOCKET_ENV, raising=False)
    sock = tmp_path / "data" / "ctrader-broker.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)
    sock.write_bytes(b"")
    with pytest.raises(SystemExit) as ei:
        runner._resolve_transport("direct", {})
    assert ei.value.code == 2
    assert "ACTIVE" in capsys.readouterr().out


def test_flag_overrides_config_transport(monkeypatch, tmp_path):
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
    monkeypatch.delenv(runner.BROKER_SOCKET_ENV, raising=False)
    # config says broker, explicit --transport direct wins (owner override)
    assert runner._resolve_transport("direct", {"transport": "broker"}) == "direct"


# ── pid_guard duplicate-start refusal (AC3) ─────────────────────────────────


def test_duplicate_start_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
    lock = tmp_path / "data" / "wave5_demo_paper.pid"
    with runner.acquire_pid_lock(lock) as guard:
        guard.write_pid()
        second = runner.acquire_pid_lock(lock)
        with pytest.raises(SystemExit) as ei:
            second.__enter__()
        assert ei.value.code == 1


def test_lock_released_and_file_removed(monkeypatch, tmp_path):
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(tmp_path))
    lock = tmp_path / "data" / "wave5_demo_paper.pid"
    with runner.acquire_pid_lock(lock) as guard:
        guard.write_pid()
    assert not lock.exists()
    # a fresh acquire succeeds after release
    with runner.acquire_pid_lock(lock) as again:
        again.write_pid()


# ── legacy path compatibility ───────────────────────────────────────────────


def test_legacy_builder_still_builds_staged_candidates():
    strategies = runner._build_strategies()
    assert len(strategies) > 0
    assert all(s.name.endswith("[demo-paper]") for s in strategies)
