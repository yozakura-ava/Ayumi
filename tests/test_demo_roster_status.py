"""Scoped tests (card eec90a23 AC1): demo-roster fills-journal root
resolution.

HR5-scoped: exercises only ``find_fills_dir`` candidate-roots precedence
(services root / legacy wt root / repo-local / none / env override) against
``tmp_path`` fixture trees — no systemctl, no broker, no live reads.

Honesty contract: when no candidate root exists, ``find_fills_dir`` returns
``None`` with the full searched list — callers render NO TRADE JOURNAL,
never fabricated fills.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "demo_roster_status", REPO / "scripts" / "demo_roster_status.py"
)
drs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(drs)

FILLS = Path("logs/wave5_demo_paper")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AYUMI_DEMO_TRADE_LOGS", raising=False)


def _mk(tmp_path, *parts):
    """Create ``<root>/logs/wave5_demo_paper`` and return the ROOT."""
    root = tmp_path.joinpath(*parts)
    (root / FILLS).mkdir(parents=True)
    return root


def test_services_root_wins_when_only_live_root_exists(tmp_path, monkeypatch):
    services = _mk(tmp_path, "services", "ayumi-engine")
    monkeypatch.setattr(drs, "SERVICES_ROOT", services)
    found, searched = drs.find_fills_dir(tmp_path / "repo", tmp_path / "broker")
    assert found == services / FILLS
    assert any("services" in p for p in searched)


def test_services_root_precedence_over_legacy_wt_root(tmp_path, monkeypatch):
    """Deterministic precedence: live services root first; legacy wt root
    only when the live root is absent (no double-counting possible —
    single first-existing root returned)."""
    services = _mk(tmp_path, "services", "ayumi-engine")
    broker_root = tmp_path / "broker"
    legacy = _mk(broker_root, "wt", "36b7e91f-service")
    monkeypatch.setattr(drs, "SERVICES_ROOT", services)
    found, searched = drs.find_fills_dir(tmp_path / "repo", broker_root)
    assert found == services / FILLS
    # searched lists both candidates in deterministic order
    assert searched.index(str(services / FILLS)) < searched.index(str(legacy / FILLS))


def test_legacy_wt_root_used_when_services_root_absent(tmp_path, monkeypatch):
    services = tmp_path / "services" / "ayumi-engine"  # not created
    broker_root = tmp_path / "broker"
    legacy = _mk(broker_root, "wt", "36b7e91f-service")
    monkeypatch.setattr(drs, "SERVICES_ROOT", services)
    found, _searched = drs.find_fills_dir(tmp_path / "repo", broker_root)
    assert found == legacy / FILLS


def test_repo_local_fallback_when_no_service_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(drs, "SERVICES_ROOT", tmp_path / "services" / "ayumi-engine")
    repo_root = tmp_path / "repo"
    local = _mk(repo_root)
    found, _searched = drs.find_fills_dir(repo_root, tmp_path / "broker")
    assert found == local / FILLS


def test_no_root_exists_honest_none(tmp_path, monkeypatch):
    """Boundary: no candidate root on disk → None + full searched list;
    empty_fills keeps an honest NO-TRADE-JOURNAL state (no fills)."""
    monkeypatch.setattr(drs, "SERVICES_ROOT", tmp_path / "services" / "ayumi-engine")
    repo_root = tmp_path / "repo"
    broker_root = tmp_path / "broker"
    found, searched = drs.find_fills_dir(repo_root, broker_root)
    assert found is None
    assert str((tmp_path / "services" / "ayumi-engine" / FILLS)) in searched
    assert str((broker_root / "wt" / "36b7e91f-service" / FILLS)) in searched
    assert str(repo_root / FILLS) in searched
    empty = drs.empty_fills(searched, "no trade journal found")
    assert empty["available"] is False
    assert empty["fills"] == 0 and empty["per_strategy"] == []


def test_env_override_beats_all_roots(tmp_path, monkeypatch):
    env_root = tmp_path / "env-override"
    (env_root / FILLS).mkdir(parents=True)
    services = _mk(tmp_path, "services", "ayumi-engine")
    monkeypatch.setattr(drs, "SERVICES_ROOT", services)
    # env override is used verbatim (full fills-dir path), per find_fills_dir
    monkeypatch.setenv("AYUMI_DEMO_TRADE_LOGS", str(env_root / FILLS))
    found, _searched = drs.find_fills_dir(tmp_path / "repo", tmp_path / "broker")
    assert found == env_root / FILLS


def test_read_fills_aggregates_rows_from_services_root(tmp_path, monkeypatch):
    """Per-strategy aggregation from a services-root journal (AC1 read path
    cites the root in output)."""
    services = _mk(tmp_path, "services", "ayumi-engine")
    (services / FILLS / "j_2026-11-28.csv").write_text(
        "strategy_id,status,closed_pnl,timestamp\n"
        "dc-rsi,closed,25.00,2026-11-28T12:00:00+00:00\n"
        "dc-rsi,closed,-10.00,2026-11-28T13:00:00+00:00\n"
        "kz-adx,open,,2026-11-28T14:00:00+00:00\n"
    )
    monkeypatch.setattr(drs, "SERVICES_ROOT", services)
    found, _searched = drs.find_fills_dir(tmp_path / "repo", tmp_path / "broker")
    assert found is not None
    report = drs.read_fills(found)
    assert report["available"] is True
    assert report["path"] == str(services / FILLS)
    assert report["fills"] == 3 and report["open"] == 1 and report["closed"] == 2
    by_sid = {r["strategy_id"]: r for r in report["per_strategy"]}
    assert by_sid["dc-rsi"]["wins"] == 1 and by_sid["dc-rsi"]["losses"] == 1
    assert by_sid["dc-rsi"]["pnl"] == pytest.approx(15.0)
