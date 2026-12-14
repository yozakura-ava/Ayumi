"""Card 51f6e373 D2 — SL remediation path safety gates (mock IPC only).

The gates that must NEVER break (all proven here against an in-process
fake broker — never the live socket, never a real amend/close):

* auto mode is CONFIG-GATED OFF: without ``auto_arm: true`` it exits 2
  BEFORE any IPC call (no positions read, no amend request);
* manual/notify (the defaults) compute/print/alert and send NOTHING;
* a wrong-side intended SL (below ref for a short) is refused as the
  target and falls to a by-construction protective market cap;
* a position already carrying a server SL is action=none (no writes);
* >=3x past the intended stop distance yields a close RECOMMENDATION
  only — the script never issues a close;
* an armed auto amend is re-verified via positions() server truth.
"""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_OPS = Path(__file__).resolve().parent.parent / "scripts" / "ops"
if str(SCRIPTS_OPS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_OPS))

import remediate_position_sl as rps  # noqa: E402


class FakeBrokerClient:
    """In-process BrokerClient stand-in: canned position snapshots + bars."""

    def __init__(self, snapshots: list[list[dict]], bars_close: float = 1.09593,
                 bars_ts: int | None = None):
        self.snapshots = snapshots
        self.bars_close = bars_close
        self.bars_ts = bars_ts or int(time.time())
        self.positions_calls = 0
        self.requests: list[tuple[str, dict]] = []
        self.trendbar_symbols: list[str] = []
        self.account_ids: list[int | None] = []

    def status(self) -> dict:
        return {"accounts_held": [49738376],
                "accounts": {"49738376": {"connected": True}}}

    def positions(self, *, account_id=None) -> dict:
        self.account_ids.append(account_id)
        snap = self.snapshots[min(self.positions_calls, len(self.snapshots) - 1)]
        self.positions_calls += 1
        return {"count": len(snap), "positions": snap, "as_of": "2026-11-25T02:00:00+00:00"}

    def fetch_trendbars(self, symbol, timeframe, start_ts, end_ts, timeout_s=None, max_pages=None):
        self.trendbar_symbols.append(symbol)
        assert (timeout_s or 0) >= 25.0, "degraded feed needs the >=25s budget"
        return {"bars": [{"ts": self.bars_ts, "close": self.bars_close}]}

    def request(self, method: str, params: dict) -> dict:
        self.requests.append((method, params))
        if method == "fetch-trendbars":
            return {"bars": [{"ts": self.bars_ts, "close": self.bars_close}]}
        return {"status": "submitted"}


def sell_row(pid: int = 306092628, sl: float | None = None, tp: float | None = 1.09493) -> dict:
    """EUR short shape; sl=None is the naked incident signature."""
    return {
        "position_id": pid,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "volume_lots": 0.5,
        "entry_price": 1.09593,
        "sl": sl,
        "tp": tp,
        "unrealized_pnl": "12.4",
    }


def write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def invoke(fake: FakeBrokerClient, argv: list[str], monkeypatch) -> tuple[int, str]:
    monkeypatch.setattr(rps, "BrokerClient", lambda *a, **k: fake)
    out = io.StringIO()
    code = rps.run(argv, out=out)
    return code, out.getvalue()


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_broker_unavailable_price_lookup_exits_3_without_sends_or_refusal(
    tmp_path, monkeypatch, capsys, mode
) -> None:
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    fake = FakeBrokerClient([[sell_row(sl=None)]])

    def broker_down(*args, **kwargs):
        raise rps.BrokerUnavailableError("socket unavailable")

    monkeypatch.setattr(rps, "current_price_reference", broker_down)
    argv = base_argv(tmp_path, PROTECTIVE_LEDGER, cfg if mode == "auto" else None)
    if mode == "auto":
        argv += ["--mode", "auto"]
    code, out = invoke(fake, argv, monkeypatch)
    err = capsys.readouterr().err
    assert code == 3
    assert "BROKER DOWN" in err
    assert "REMEDIATION REFUSED" not in err
    assert "E_NO_PRICE_REF" not in err
    assert out == ""
    assert fake.requests == []


def test_oversize_max_ref_age_warns(tmp_path, monkeypatch, caplog) -> None:
    fake = FakeBrokerClient([[sell_row(sl=1.09693)]])
    with caplog.at_level("WARNING", logger="ayumi.ops.remediate_position_sl"):
        code, _ = invoke(
            fake,
            base_argv(tmp_path, PROTECTIVE_LEDGER, None)
            + ["--max-ref-age-s", "3601"],
            monkeypatch,
        )
    assert code == 0
    assert any("3601.0" in r.message and "300s default" in r.message
               for r in caplog.records)


def test_compute_target_sl_non_numeric_ref_price_is_typed_refusal() -> None:
    with pytest.raises(rps.NoPriceReferenceError) as caught:
        rps.compute_target_sl("sell", "not-a-price", None, 20.0)
    assert isinstance(caught.value.__cause__, ValueError)


def base_argv(tmp_path: Path, ledger_rows: list[dict], config: Path | None) -> list[str]:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        "".join(json.dumps(r) + "\n" for r in ledger_rows), encoding="utf-8"
    )
    argv = [
        "--position-id", "306092628",
        "--ledger", str(ledger),
        "--alerts", str(tmp_path / "alerts.jsonl"),
    ]
    if config is not None:
        argv += ["--config", str(config)]
    return argv


PROTECTIVE_LEDGER = [
    {"position_id": 306092628, "sl_price": 1.09693, "entry_price": 1.09593,
     "symbol": "EURUSD", "exit_reason": "open"}
]


def test_auto_mode_refused_without_auto_arm_before_any_ipc(tmp_path, monkeypatch) -> None:
    """No auto_arm -> exit 2 BEFORE any IPC call (gate precedes the reads)."""
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": False})
    fake = FakeBrokerClient([[sell_row()]])
    code, out = invoke(
        fake, base_argv(tmp_path, PROTECTIVE_LEDGER, cfg) + ["--mode", "auto"], monkeypatch
    )
    assert code == 2, out
    assert "AUTO REMEDIATION REFUSED" in out
    assert fake.positions_calls == 0, "gate must fire before the positions read"
    assert fake.requests == [], "nothing may reach the wire"


def test_auto_mode_refused_with_missing_config_default_off(tmp_path, monkeypatch) -> None:
    fake = FakeBrokerClient([[sell_row()]])
    code, out = invoke(
        fake,
        base_argv(tmp_path, PROTECTIVE_LEDGER, tmp_path / "absent.json") + ["--mode", "auto"],
        monkeypatch,
    )
    assert code == 2, out
    assert fake.positions_calls == 0
    assert fake.requests == []


def test_manual_mode_prints_plan_and_sends_nothing(tmp_path, monkeypatch) -> None:
    fake = FakeBrokerClient([[sell_row(sl=None)]])
    code, out = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0, out
    assert "MODE=manual: plan printed, NOTHING sent" in out
    assert '"target_sl": 1.09693' in out
    assert fake.requests == [], "manual mode must not touch the amend wire"
    assert '"action": "amend"' in out
    assert '"target_basis": "intended_still_protective"' in out


def test_stale_reference_is_typed_refusal_without_plan_or_widening(
    tmp_path, monkeypatch, capsys
) -> None:
    stale = FakeBrokerClient([[sell_row(sl=None)]], bars_ts=1)
    fallback_calls = 0
    target_calls = 0
    original_fallback = rps.compute_fallback_sl
    original_target = rps.compute_target_sl

    def count_fallback(*args, **kwargs):
        nonlocal fallback_calls
        fallback_calls += 1
        return original_fallback(*args, **kwargs)

    def count_target(*args, **kwargs):
        nonlocal target_calls
        target_calls += 1
        return original_target(*args, **kwargs)

    monkeypatch.setattr(rps, "compute_fallback_sl", count_fallback)
    monkeypatch.setattr(rps, "compute_target_sl", count_target)
    code, out = invoke(stale, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 4
    assert out == ""
    assert "E_REF_PRICE_STALE" in capsys.readouterr().err
    assert fallback_calls == 0
    assert target_calls == 0
    assert stale.requests == []


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_no_price_reference_refuses_without_plan_widening_or_alert(
    tmp_path, monkeypatch, capsys, mode
) -> None:
    """A lookup that yields no usable price must fail closed before planning."""
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    alerts = tmp_path / "alerts.jsonl"
    row = sell_row(sl=None)
    row["symbol"] = "EURUSD"
    fake = FakeBrokerClient([[row]])
    fallback_calls = 0
    target_calls = 0

    def no_price(*args, **kwargs):
        raise RuntimeError("no recent M1 bars served")

    original_fallback = rps.compute_fallback_sl
    original_target = rps.compute_target_sl

    def count_fallback(*args, **kwargs):
        nonlocal fallback_calls
        fallback_calls += 1
        return original_fallback(*args, **kwargs)

    def count_target(*args, **kwargs):
        nonlocal target_calls
        target_calls += 1
        return original_target(*args, **kwargs)

    monkeypatch.setattr(rps, "current_price_reference", no_price)
    monkeypatch.setattr(rps, "compute_fallback_sl", count_fallback)
    monkeypatch.setattr(rps, "compute_target_sl", count_target)
    argv = base_argv(tmp_path, PROTECTIVE_LEDGER, cfg if mode == "auto" else None)
    argv += ["--alerts", str(alerts)]
    if mode == "auto":
        argv += ["--mode", "auto"]

    code, out = invoke(fake, argv, monkeypatch)
    err = capsys.readouterr().err
    assert code == 4
    assert "E_NO_PRICE_REF" in err
    assert "REMEDIATION REFUSED" in err
    assert "Traceback" not in err
    assert out == ""
    assert fake.requests == []
    assert not alerts.exists() or alerts.read_text(encoding="utf-8") == ""
    assert target_calls == 0
    assert fallback_calls == 0


def test_fresh_reference_plan_includes_timestamp_and_unchanged_target(tmp_path, monkeypatch) -> None:
    fresh = FakeBrokerClient([[sell_row(sl=None)]])
    code, out = invoke(fresh, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0, out
    plan = json.loads(out[out.index("{"): out.rindex("}") + 1])
    assert plan["ref_ts"] == fresh.bars_ts
    assert plan["target_sl"] == pytest.approx(1.09693)
    assert plan["fallback_sl"] is not None
    assert fresh.requests == []


def test_notify_mode_appends_alert_row_sends_nothing(tmp_path, monkeypatch) -> None:
    alerts = tmp_path / "alerts.jsonl"
    fake = FakeBrokerClient([[sell_row(sl=None)]])
    argv = base_argv(tmp_path, PROTECTIVE_LEDGER, None) + ["--mode", "notify"]
    code, out = invoke(fake, argv, monkeypatch)
    assert code == 0, out
    assert fake.requests == [], "notify mode must not touch the amend wire"
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    assert any(r["category"] == "position_sl_remediation_notify" and r["sent"] is False
               for r in rows)


def test_wrong_side_intended_sl_falls_to_protective_market_cap(tmp_path, monkeypatch) -> None:
    """Sell with intended SL BELOW ref (wrong side) -> market cap ABOVE ref."""
    wrong_side_ledger = [
        {"position_id": 306092628, "sl_price": 1.09500, "exit_reason": "open"}
    ]
    fake = FakeBrokerClient([[sell_row(sl=None)]])
    code, out = invoke(fake, base_argv(tmp_path, wrong_side_ledger, None), monkeypatch)
    assert code == 0, out
    assert '"target_basis": "market_cap_beyond_current"' in out
    assert '"ref_price": 1.09593' in out
    # cap = ref * (1 + 20bps) for a sell — strictly ABOVE the current price
    plan = json.loads(out[out.index("{"): out.rindex("}") + 1])
    assert plan["target_sl"] > plan["ref_price"]
    assert plan["target_sl"] == pytest.approx(1.09593 * (1.0 + 20.0 / 10_000.0))


def test_already_protected_position_is_action_none(tmp_path, monkeypatch) -> None:
    fake = FakeBrokerClient([[sell_row(sl=1.09693)]])
    code, out = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0, out
    assert '"action": "none"' in out
    assert "server SL already present" in out
    assert fake.trendbar_symbols == [], "no price fetch needed for a protected position"
    assert fake.requests == []


def test_close_recommendation_fires_at_3x_but_never_executes(tmp_path, monkeypatch) -> None:
    """ref 1.09900 vs entry 1.09593 / stop 0.001 -> 3.07x excursion."""
    deep = FakeBrokerClient([[sell_row(sl=None)]], bars_close=1.09900)
    code, out = invoke(deep, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0, out
    assert "CLOSE-AT-MARKET RECOMMENDATION" in out
    assert '"close_recommended": true' in out
    assert deep.requests == [], "a recommendation must never become a wire send"


def test_armed_auto_amends_then_reverifies_via_positions(tmp_path, monkeypatch) -> None:
    """auto_arm:true -> exactly one amend request, verdict re-read from server."""
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    # snapshot 0: naked; snapshot 1 (post-amend reconcile): SL present
    fake = FakeBrokerClient([[sell_row(sl=None)], [sell_row(sl=1.09693)]])
    alerts = tmp_path / "alerts.jsonl"
    argv = (
        base_argv(tmp_path, PROTECTIVE_LEDGER, cfg)
        + ["--mode", "auto", "--alerts", str(alerts)]
    )
    code, out = invoke(fake, argv, monkeypatch)
    assert code == 0, out
    assert len(fake.requests) == 1
    method, params = fake.requests[0]
    assert method == "amend-position"
    assert params["position_id"] == 306092628
    assert params["sl"] == pytest.approx(1.09693)
    assert params["tp"] == pytest.approx(1.09493)
    assert fake.positions_calls == 2, "amend verdict must re-verify via positions()"
    assert '"sl_verified": true' in out
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    assert any(r["category"] == "position_sl_amend_verified" for r in rows)


def test_armed_auto_unverified_after_amend_fails_loud_exit_1(tmp_path, monkeypatch) -> None:
    """Amend acked but positions() still shows no SL -> CRITICAL alert, exit 1."""
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    fake = FakeBrokerClient([[sell_row(sl=None)], [sell_row(sl=None)]])
    alerts = tmp_path / "alerts.jsonl"
    argv = (
        base_argv(tmp_path, PROTECTIVE_LEDGER, cfg)
        + ["--mode", "auto", "--alerts", str(alerts)]
    )
    code, out = invoke(fake, argv, monkeypatch)
    assert code == 1, out
    assert '"sl_verified": false' in out
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    assert any(r["category"] == "position_sl_amend_unverified" for r in rows)


def test_account_id_binds_positions_price_and_amend_calls(tmp_path, monkeypatch) -> None:
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    fake = FakeBrokerClient([[sell_row(sl=None)], [sell_row(sl=1.09693)]])
    argv = (base_argv(tmp_path, PROTECTIVE_LEDGER, cfg)
            + ["--account-id", "49738376", "--mode", "auto"])
    code, out = invoke(fake, argv, monkeypatch)
    assert code == 0, out
    assert fake.account_ids == [49738376, 49738376]
    trend = [p for method, p in fake.requests if method == "fetch-trendbars"]
    amend = [p for method, p in fake.requests if method == "amend-position"]
    assert trend and trend[0]["account_id"] == 49738376
    assert amend and amend[0]["account_id"] == 49738376


def test_unknown_account_refused_before_positions_or_send(tmp_path, monkeypatch, capsys) -> None:
    fake = FakeBrokerClient([[sell_row(sl=None)]])
    argv = base_argv(tmp_path, PROTECTIVE_LEDGER, None) + ["--account-id", "123"]
    code, out = invoke(fake, argv, monkeypatch)
    assert code == 4
    assert out == ""
    err = capsys.readouterr().err
    assert "E_UNKNOWN_ACCOUNT" in err
    assert "account 123" in err
    assert fake.account_ids == []
    assert fake.requests == []


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_string_entry_price_live_repro_is_normalised(tmp_path, monkeypatch, capsys, mode):
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    first = sell_row(sl=None)
    first["entry_price"] = "1.09593"
    snapshots = [[first]] if mode == "manual" else [[first], [sell_row(sl=1.09693)]]
    fake = FakeBrokerClient(snapshots)
    argv = base_argv(tmp_path, PROTECTIVE_LEDGER, cfg if mode == "auto" else None)
    if mode == "auto":
        argv += ["--mode", "auto"]
    code, out = invoke(fake, argv, monkeypatch)
    assert code == 0, capsys.readouterr().err
    plan = json.loads(out[out.index("{"): out.index("}") + 1])
    assert plan["action"] == "amend"
    assert plan["entry_price"] == 1.09593
    assert isinstance(plan["entry_price"], float)
    assert len(fake.requests) == (1 if mode == "auto" else 0)


@pytest.mark.parametrize("field", ["entry_price", "sl", "tp", "volume_lots"])
@pytest.mark.parametrize("bad", ["not-a-number", True, "nan", "inf", 10**400])
@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_bad_position_fields_refuse_before_lookup(
    tmp_path, monkeypatch, capsys, field, bad, mode
):
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    row = sell_row(sl=None)
    row[field] = bad
    fake = FakeBrokerClient([[row]])
    alerts = tmp_path / "alerts.jsonl"
    argv = base_argv(tmp_path, PROTECTIVE_LEDGER, cfg if mode == "auto" else None)
    argv += ["--alerts", str(alerts)]
    if mode == "auto":
        argv += ["--mode", "auto"]
    code, out = invoke(fake, argv, monkeypatch)
    err = capsys.readouterr().err
    assert code == 4
    assert "E_BAD_POSITION_FIELD" in err and field in err
    assert "Traceback" not in err
    assert out == ""
    assert not alerts.exists() or alerts.read_text(encoding="utf-8") == ""
    assert fake.requests == []
    assert fake.trendbar_symbols == []


@pytest.mark.parametrize("field,value", [
    ("entry_price", "0"), ("entry_price", "-1"), ("volume_lots", 0),
    ("sl", "-0.5"), ("tp", "-1"),
])
def test_position_numeric_ranges_refuse(tmp_path, monkeypatch, capsys, field, value):
    row = sell_row(sl=None)
    row[field] = value
    fake = FakeBrokerClient([[row]])
    code, out = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    err = capsys.readouterr().err
    assert code == 4 and "E_BAD_POSITION_FIELD" in err and field in err
    assert out == "" and fake.requests == [] and fake.trendbar_symbols == []


def test_numeric_string_sl_is_action_none(tmp_path, monkeypatch):
    row = sell_row(sl="1.09693")
    fake = FakeBrokerClient([[row]])
    code, out = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0
    plan = json.loads(out[out.index("{"): out.index("}") + 1])
    assert plan["action"] == "none" and plan["sl_server"] == 1.09693
    assert isinstance(plan["sl_server"], float) and fake.trendbar_symbols == []


def test_numeric_string_tp_is_preserved_for_auto(tmp_path, monkeypatch):
    cfg = write_json(tmp_path / "cfg.json", {"auto_arm": True})
    row = sell_row(sl=None)
    row["tp"] = "1.09493"
    fake = FakeBrokerClient([[row], [sell_row(sl=1.09693)]])
    code, _ = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, cfg) + ["--mode", "auto"], monkeypatch)
    assert code == 0 and len(fake.requests) == 1
    assert fake.requests[0][1]["tp"] == 1.09493
    assert isinstance(fake.requests[0][1]["tp"], float)


def test_numeric_string_volume_proceeds(tmp_path, monkeypatch):
    row = sell_row(sl=1.09693)
    row["volume_lots"] = "0.5"
    fake = FakeBrokerClient([[row]])
    code, _ = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0


@pytest.mark.parametrize("entry", [None, ""])
def test_absent_entry_price_keeps_fallback_degrade(tmp_path, monkeypatch, entry):
    row = sell_row(sl=None)
    row["entry_price"] = entry
    fake = FakeBrokerClient([[row]])
    code, out = invoke(fake, base_argv(tmp_path, PROTECTIVE_LEDGER, None), monkeypatch)
    assert code == 0
    plan = json.loads(out[out.index("{"): out.index("}") + 1])
    assert plan["fallback_basis"] == "fallback_refused_no_entry"
    assert plan["close_recommended"] is False


def test_numeric_pure_function_guards():
    assert rps.close_recommendation("sell", "1.09593", 1.09693, 1.09900)
    assert not rps.close_recommendation("sell", "garbage", 1.09693, 1.09900)
    assert rps.compute_fallback_sl("sell", "1.09593", 1.09593, 1.09693, 20.0) == \
        rps.compute_fallback_sl("sell", 1.09593, 1.09593, 1.09693, 20.0)
