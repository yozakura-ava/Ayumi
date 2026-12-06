"""Unit tests for scripts/demo_roster_status.py (card efccc5b9).

All external effects are mocked: subprocess.run (systemctl) and BrokerClient
(CTrade broker socket). No real broker, systemd unit, or journal is touched.
"""

from __future__ import annotations

import csv
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ctrader_broker.errors import BrokerUnavailableError

_MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "demo_roster_status.py"
)
_spec = importlib.util.spec_from_file_location("demo_roster_status", _MODULE_PATH)
drs = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(drs)

NOW = datetime(2026, 11, 26, 22, 0, 0, tzinfo=timezone.utc)

RUNNER_OVERRIDE = '''\
    ftmo = FTMOConfig(
        daily_loss_limit_pct=0.03,      # FTMO 1-Step Standard 3% daily
        total_drawdown_limit_pct=0.10,  # FTMO 10% total
        max_trades_per_day=4,
        max_positions=2,
        min_risk_reward=0.0,
    )
'''

ROSTER_YAML = """\
schema: demo_roster_v1
account: ACCT_SLOT_A
transport: broker
starting_balance: 10000.0
auto_enable_cap: 11
strategies:
  - candidate_id: kz-adx-m5-usdjpy-47
    family: killzone_adx_grid_v5
    symbol: USDJPY
    tf: M5
    params: {adx_threshold: 20.0}
    enabled: true
  - candidate_id: dc-rsi-m5-eurusd-11
    family: donchian_rsi_grid_v5
    symbol: EURUSD
    tf: M5
    enabled: false
"""

AME_YAML = """\
schema: ame.slots/1
slots:
  - slot_id: eurusd-m5-demo
    symbol: EURUSD
    timeframe: 5
    strategy: demo-qualifier
    enabled: true
    warmup_bars: 20
    params: {}
"""

CSV_HEADER = [
    "trade_id", "timestamp", "symbol", "direction", "volume", "entry_price",
    "stop_loss", "take_profit", "exit_price", "closed_pnl", "status",
    "comment", "strategy_id",
]


def _row(ts, pnl, status, sid):
    return {
        "trade_id": "t1", "timestamp": ts, "symbol": "USDJPY",
        "direction": "BUY", "volume": "0.01", "entry_price": "150.0",
        "stop_loss": "", "take_profit": "", "exit_price": "150.1",
        "closed_pnl": pnl, "status": status, "comment": "", "strategy_id": sid,
    }


def _write_journal(fills_dir: Path, rows: list[dict]) -> None:
    fills_dir.mkdir(parents=True)
    with (fills_dir / "demo_2026-11-26.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADER)
        writer.writeheader()
        writer.writerows(rows)


# ── mocks ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _hermetic_fills_search(tmp_path, monkeypatch):
    """Isolate the fills-journal search from the HOST (card d26c62ce rework).

    ``find_fills_dir`` prefers the live systemd SERVICES_ROOT journal over
    the repo-local one; on the dev host that journal exists, so these tests
    silently aggregated the live service's fills (observed 2026-12-06:
    4 pre-existing failures on pristine base 3f710d02). Point SERVICES_ROOT
    and the env override at the tmp tree so only the fixture journal counts.
    """
    monkeypatch.setattr(drs, "SERVICES_ROOT", tmp_path / "no-services-root")
    monkeypatch.delenv("AYUMI_DEMO_TRADE_LOGS", raising=False)



class BrokerConnected:
    def __init__(self, socket_path=None):
        self.socket_path = socket_path

    def status(self):
        return {
            "v": 1,
            "broker": "ctrader-broker",
            "pid": 4242,
            "connected": True,
            "session_state": "connected",
            "account_id": "ACCT_SLOT_A",
            "token": {"expires_at": "2026-12-18T06:00:00+00:00", "ttl_s": 1857600.0},
            "reconnect": {"next_retry_in_s": None},
            "feed": {"subscribers": 2},
        }


class BrokerDown:
    def __init__(self, socket_path=None):
        self.socket_path = socket_path

    def status(self):
        raise BrokerUnavailableError(f"no broker socket at {self.socket_path}")


def patch_broker(monkeypatch, cls, socket="/fake/ctrader-broker.sock"):
    monkeypatch.setattr(drs, "BrokerClient", cls)
    monkeypatch.setattr(drs, "default_socket_path", lambda: Path(socket))


def patch_unit(monkeypatch, state="active", sub="running"):
    def fake_run(args, capture_output=False, text=False, timeout=None):
        class Proc:
            stdout = ""
            returncode = 0

        proc = Proc()
        if "is-active" in args:
            proc.stdout = state + "\n"
        else:
            proc.stdout = (sub or "") + "\n"
        return proc

    monkeypatch.setattr(drs.subprocess, "run", fake_run)


def make_tree(tmp_path, *, roster=True, ame=True, probe="ok", fills=False):
    repo = tmp_path / "repo"
    broker_root = tmp_path / "broker-root"
    (repo / "src" / "forex_bot").mkdir(parents=True)
    (broker_root / "data" / "ops").mkdir(parents=True)
    (repo / "src" / "forex_bot" / "run_wave5_paper_demo.py").write_text(
        "def x():\n" + RUNNER_OVERRIDE + "\n"
    )
    if roster:
        path = repo / "config" / "engines" / "slot-a" / "demo-roster.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(ROSTER_YAML)
    if ame:
        path = broker_root / "config" / "engines" / "slot-a" / "watched" / "manifest.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(AME_YAML)
    if probe == "ok":
        ts = (NOW - timedelta(hours=2)).isoformat()
        line = {"timestamp": ts, "exit_code": 0, "status": "verified_auth_ok"}
    elif probe == "failed":
        ts = (NOW - timedelta(hours=2)).isoformat()
        line = {"timestamp": ts, "exit_code": 2, "status": "probe_failed"}
    elif probe == "stale":
        ts = (NOW - timedelta(hours=30)).isoformat()
        line = {"timestamp": ts, "exit_code": 0, "status": "verified_auth_ok"}
    else:  # missing
        line = None
    if line is not None:
        (broker_root / "data" / "ops" / "ctrader_credential_health.jsonl").write_text(
            json.dumps(line) + "\n"
        )
    if fills:
        _write_journal(
            repo / "logs" / "wave5_demo_paper",
            [
                # 20:0xZ = 21:0x CET — inside NOW's Prague trading day
                # (2026-11-26; midnight CE(S)T boundary, owner ruling
                # 2026-12-06, card d26c62ce).
                _row("2026-11-26T20:00:00+00:00", "50.0", "closed", "kz-adx-m5-usdjpy-47"),
                _row("2026-11-26T20:05:00+00:00", "-30.0", "closed", "kz-adx-m5-usdjpy-47"),
                _row("2026-11-26T20:10:00+00:00", "20.0", "closed", "dc-rsi-m5-eurusd-11"),
                _row("2026-11-26T20:15:00+00:00", "", "open", "dc-rsi-m5-eurusd-11"),
            ],
        )
    return repo, broker_root


# ── tests ──────────────────────────────────────────────────────────────────


def test_healthy_mock_state_exit_zero(tmp_path, monkeypatch):
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)

    assert report["exit_code"] == 0
    assert report["verdict"] == "healthy"
    assert report["broker"]["connected"] is True
    assert report["broker"]["token_ttl_s"] == 1857600.0
    assert report["unit"]["active_state"] == "active"
    assert report["roster_config"]["enabled_slots"] == 1
    assert report["roster_config"]["disabled_slots"] == 1
    assert report["ame_manifest"]["slot_count"] == 1
    assert report["credential_probe"]["verdict"] == "ok"
    # fills: 2 closed + 1 open for kz (1 win/1 loss), 1 closed + 1 open for dc
    assert report["fills"]["available"] is True
    assert report["fills"]["fills"] == 4
    assert report["fills"]["closed"] == 3
    assert report["fills"]["wins"] == 2
    assert report["fills"]["losses"] == 1
    kz = next(r for r in report["fills"]["per_strategy"]
              if r["strategy_id"] == "kz-adx-m5-usdjpy-47")
    assert kz == {"strategy_id": "kz-adx-m5-usdjpy-47", "fills": 2, "closed": 2,
                  "wins": 1, "losses": 1, "pnl": 20.0}
    # daily DD: trading-day 2026-11-26 (Prague calendar date) → pnl 40.0, no breach
    assert report["daily_dd"]["available"] is True
    assert report["daily_dd"]["daily_realized_pnl"] == 40.0
    assert report["daily_dd"]["daily_dd_breach"] is False
    assert report["daily_dd"]["daily_trades_breach"] is False
    assert "run_wave5_paper_demo.py" in report["ftmo_limits"]["source"]
    assert report["ftmo_limits"]["max_trades_per_day"] == 4
    assert report["ftmo_limits"]["max_concurrent_positions"] == 2


def test_zero_live_honest_state_exit_nonzero(tmp_path, monkeypatch):
    """No journal, unit inactive, broker down — honest states, no fabrication."""
    repo, broker_root = make_tree(tmp_path, roster=False, ame=False,
                                  probe="missing", fills=False)
    patch_broker(monkeypatch, BrokerDown)
    patch_unit(monkeypatch, "inactive", "dead")

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)

    assert report["exit_code"] != 0  # broker down dominates (3)
    assert report["broker"]["available"] is False
    assert report["broker"]["connected"] is None
    assert report["unit"]["active_state"] == "inactive"
    assert report["roster_config"]["available"] is False
    assert report["roster_config"]["slots"] == []
    assert report["ame_manifest"]["available"] is False
    assert report["ame_manifest"]["slot_count"] == 0
    assert report["fills"]["available"] is False
    assert report["fills"]["fills"] == 0
    assert report["fills"]["total_pnl"] == 0.0
    assert report["fills"]["per_strategy"] == []
    assert report["daily_dd"]["available"] is False
    assert report["daily_dd"]["daily_realized_pnl"] is None
    assert report["credential_probe"]["verdict"] == "missing"

    markdown = drs.render_markdown(report)
    assert "BROKER DOWN" in markdown
    assert "NO TRADE JOURNAL" in markdown
    assert "no AME manifest" in markdown
    assert "NO PROBE RECORD" in markdown


def test_markdown_and_json_both_produced(tmp_path, monkeypatch):
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")
    md_path = tmp_path / "artifacts" / "status.md"
    json_path = tmp_path / "artifacts" / "status.json"

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(drs.render_markdown(report))
    json_path.write_text(json.dumps(report, indent=2) + "\n")

    assert md_path.exists() and md_path.read_text().strip()
    markdown = md_path.read_text()
    for heading in ("Broker health (PRIMARY)", "Engine unit", "Roster config",
                    "AME watched manifest", "Per-strategy fills",
                    "Daily DD vs FTMO limits", "Credential probe", "Verdict:"):
        assert heading in markdown
    loaded = json.loads(json_path.read_text())
    assert loaded["schema"] == "demo_roster_status/1"
    assert loaded["exit_code"] == report["exit_code"]


def test_default_stdout_markdown(tmp_path, monkeypatch, capsys):
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=False)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)
    text = drs.render_markdown(report)
    print(text, end="")

    out = capsys.readouterr().out
    assert out.startswith("# Demo roster status")
    assert report["fills"]["available"] is False


def test_exit_code_mapping(tmp_path, monkeypatch):
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=False)

    # broker down (+unit inactive) → 3 (primary precedence)
    patch_broker(monkeypatch, BrokerDown)
    patch_unit(monkeypatch, "inactive", "dead")
    assert drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)["exit_code"] == 3

    # healthy broker + failed probe + active unit → 1
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")
    fail_repo, fail_root = make_tree(tmp_path / "c", probe="failed", fills=False)
    assert drs.collect_status(repo_root=fail_repo, broker_root=fail_root, now=NOW)["exit_code"] == 1

    # healthy broker + ok probe + inactive unit → 2
    off_repo, off_root = make_tree(tmp_path / "d", probe="ok", fills=False)
    patch_unit(monkeypatch, "failed", "failed")
    assert drs.collect_status(repo_root=off_repo, broker_root=off_root, now=NOW)["exit_code"] == 2

    # everything healthy → 0
    patch_unit(monkeypatch, "active", "running")
    assert drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)["exit_code"] == 0


def test_missing_probe_record_is_failed_probe(tmp_path, monkeypatch):
    repo, broker_root = make_tree(tmp_path, probe="missing", fills=False)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)

    assert report["credential_probe"]["verdict"] == "missing"
    assert report["exit_code"] == 1


def test_stale_probe_reported_but_not_fatal(tmp_path, monkeypatch):
    repo, broker_root = make_tree(tmp_path, probe="stale", fills=False)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)

    assert report["credential_probe"]["verdict"] == "stale"
    assert report["exit_code"] == 0


def test_ftmo_limits_runner_override_then_defaults_fallback(tmp_path, monkeypatch):
    repo, _ = make_tree(tmp_path, roster=False, ame=False, probe="missing",
                        fills=False)
    limits = drs.read_ftmo_limits(repo)
    assert limits["available"] is True
    assert limits["daily_loss_limit_pct"] == 0.03
    assert limits["total_drawdown_limit_pct"] == 0.10
    assert limits["max_trades_per_day"] == 4
    assert limits["max_concurrent_positions"] == 2
    assert "run_wave5_paper_demo.py" in limits["source"]

    # fallback: no parseable runner → risk/ftmo_params.py dataclass defaults
    (repo / "src" / "forex_bot" / "run_wave5_paper_demo.py").write_text("pass\n")
    fallback = drs.read_ftmo_limits(repo)
    assert fallback["available"] is True
    assert "ftmo_params.py" in fallback["source"]
    assert fallback["daily_loss_limit_pct"] == 0.03
    assert fallback["total_drawdown_limit_pct"] == 0.10


def test_daily_dd_trading_day_window_and_breaches(tmp_path, monkeypatch):
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=False)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")
    # 5 closed trades today, pnl -350 → daily DD 3.5% > 3% limit AND 5 > 4 trades
    rows = [
        _row("2026-11-26T20:00:00+00:00", "-70.0", "closed", "s1"),
        _row("2026-11-26T20:01:00+00:00", "-70.0", "closed", "s1"),
        _row("2026-11-26T20:02:00+00:00", "-70.0", "closed", "s1"),
        _row("2026-11-26T20:03:00+00:00", "-70.0", "closed", "s2"),
        _row("2026-11-26T20:04:00+00:00", "-70.0", "closed", "s2"),
        # 20:00Z Nov 25 = 21:00 CET Nov 25 — previous Prague trading day
        # (2026-11-25; rolls at midnight CE(S)T = 23:00Z); must NOT count
        # into today's daily DD
        _row("2026-11-25T20:00:00+00:00", "-5000.0", "closed", "s1"),
    ]
    _write_journal(repo / "logs" / "wave5_demo_paper", rows)

    report = drs.collect_status(repo_root=repo, broker_root=broker_root, now=NOW)
    dd = report["daily_dd"]

    assert dd["available"] is True
    assert dd["daily_closed_trades"] == 5
    assert dd["daily_realized_pnl"] == pytest.approx(-350.0)
    assert dd["daily_dd_pct"] == pytest.approx(3.5)
    assert dd["daily_dd_breach"] is True
    assert dd["daily_trades_breach"] is True
    # total includes yesterday: -350 + -5000 → 53.5% > 10%
    assert dd["total_realized_pnl"] == pytest.approx(-5350.0)
    assert dd["total_dd_breach"] is True


def test_main_writes_both_outputs_and_returns_exit_code(tmp_path, monkeypatch):
    """main() path with --out/--json: repo-root resolution pointed at the tmp
    tree via captured originals (no recursion) + AYUMI_BROKER_ROOT env."""
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)
    patch_broker(monkeypatch, BrokerConnected)
    patch_unit(monkeypatch, "active", "running")
    monkeypatch.setenv("AYUMI_BROKER_ROOT", str(broker_root))
    md_path = tmp_path / "reports" / "demo-roster-status.md"
    json_path = tmp_path / "reports" / "demo-roster-status.json"

    # capture originals BEFORE monkeypatching (a lambda re-reading the module
    # attr would recurse onto itself)
    orig_roster = drs.load_roster_config
    orig_ame = drs.load_ame_manifest
    orig_fills_dir = drs.find_fills_dir
    orig_limits = drs.read_ftmo_limits
    monkeypatch.setattr(drs, "load_roster_config",
                        lambda r, b, **kw: orig_roster(repo, broker_root))
    monkeypatch.setattr(drs, "load_ame_manifest",
                        lambda r, b, **kw: orig_ame(repo, broker_root))
    monkeypatch.setattr(drs, "find_fills_dir",
                        lambda r, b: orig_fills_dir(repo, broker_root))
    monkeypatch.setattr(drs, "read_ftmo_limits",
                        lambda r: orig_limits(repo))

    rc = drs.main(["--out", str(md_path), "--json", str(json_path)])

    assert rc == 0
    assert md_path.exists()
    assert json_path.exists()
    loaded = json.loads(json_path.read_text())
    assert loaded["verdict"] == "healthy"
    assert "Broker health (PRIMARY): CONNECTED" in md_path.read_text()


# ── card 15e0c31a: primary-account unit-name fallback ────────────────────
# Synthetic primary account id — NEVER the live account literal (HR55 /
# ayumi-account-bare-digits rule; the live id is masked in card records).
PRIMARY_ID = "acct-primary-1"



def test_unit_name_for_primary_account_falls_back_to_plain_unit():
    """The broker's primary account id resolves to the PLAIN unit, not the template."""
    # numeric primary id (the live shape: ayumi-demo-roster.service)
    assert drs.unit_name_for(PRIMARY_ID, primary_account_id=PRIMARY_ID) == drs.UNIT_NAME
    # broker IPC ids are not CLI-pattern-constrained — uppercase still matches
    assert drs.unit_name_for("ACCT_SLOT_A", primary_account_id="ACCT_SLOT_A") == drs.UNIT_NAME
    # no account → plain unit (unchanged default behavior)
    assert drs.unit_name_for(None) == drs.UNIT_NAME
    assert drs.unit_name_for(None, primary_account_id=PRIMARY_ID) == drs.UNIT_NAME


def test_unit_name_for_non_primary_uses_template():
    """Any account that is NOT the primary keeps the template instance name."""
    assert drs.unit_name_for("slot-b", primary_account_id=PRIMARY_ID) == f"{drs.UNIT_NAME}@slot-b"
    assert drs.unit_name_for("slot-b") == f"{drs.UNIT_NAME}@slot-b"
    # unsafe slot names still refused when they don't match the primary
    try:
        drs.unit_name_for("BAD_SLOT!", primary_account_id=PRIMARY_ID)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_collect_status_primary_account_uses_plain_unit(tmp_path, monkeypatch):
    """--account <primary id> probes the plain unit (was exit 2 assuming the template)."""
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)

    class BrokerPrimaryNumeric(BrokerConnected):
        def status(self):
            st = super().status()
            st["account_id"] = PRIMARY_ID
            return st

    patch_broker(monkeypatch, BrokerPrimaryNumeric)
    seen_units = []

    def unit_recorder(unit):
        seen_units.append(unit)
        return {"active_state": "active", "sub_state": "running"}

    report = drs.collect_status(
        repo_root=repo, broker_root=broker_root, now=NOW,
        unit_fn=unit_recorder, account=PRIMARY_ID,
    )
    assert seen_units == [drs.UNIT_NAME]
    assert report["unit"]["active_state"] == "active"


def test_collect_status_non_primary_account_uses_template_unit(tmp_path, monkeypatch):
    """A second-roster slot still probes the template instance unit."""
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)
    patch_broker(monkeypatch, BrokerConnected)
    seen_units = []

    def unit_recorder(unit):
        seen_units.append(unit)
        return {"active_state": "active", "sub_state": "running"}

    drs.collect_status(
        repo_root=repo, broker_root=broker_root, now=NOW,
        unit_fn=unit_recorder, account="slot-b",
    )
    assert seen_units == [f"{drs.UNIT_NAME}@slot-b"]


def test_collect_status_explicit_unit_overrides(tmp_path, monkeypatch):
    """--unit wins over both the primary fallback and the template name."""
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)
    patch_broker(monkeypatch, BrokerConnected)
    seen_units = []

    def unit_recorder(unit):
        seen_units.append(unit)
        return {"active_state": "active", "sub_state": "running"}

    drs.collect_status(
        repo_root=repo, broker_root=broker_root, now=NOW,
        unit_fn=unit_recorder, account=PRIMARY_ID, unit_override="my-custom.service",
    )
    assert seen_units == ["my-custom.service"]


def test_main_unit_flag_passthrough(tmp_path, monkeypatch, capsys):
    """--unit flows from the CLI into collect_status."""
    repo, broker_root = make_tree(tmp_path, probe="ok", fills=True)
    monkeypatch.setattr(drs, "REPO_ROOT", repo)
    monkeypatch.setattr(drs, "resolve_broker_root", lambda: broker_root)
    captured = {}

    def fake_collect(*, repo_root, account=None, unit_override=None, **kw):
        captured["account"] = account
        captured["unit_override"] = unit_override
        return {"exit_code": 0, "verdict": "healthy"}

    monkeypatch.setattr(drs, "collect_status", fake_collect)
    monkeypatch.setattr(drs, "render_markdown", lambda report: "md")
    rc = drs.main(["--unit", "ayumi-demo-roster@slot-b"])
    assert rc == 0
    assert captured["unit_override"] == "ayumi-demo-roster@slot-b"
