"""Card a10f24b3 — safety ops scripts fail closed on dead/absent data.

Pins, per the card ACs:
1. The folded defect: remediate_position_sl.compute_target_sl / build_plan
   refuse TYPED (NoPriceReferenceError, E_NO_PRICE_REF) when no live price
   reference exists — never a raw TypeError (reproduced 2026-12-13,
   --mode manual, positions 310498498/310505169).
2. Each script's IMPLICIT default intent ledger is the live services-root
   absolute path, and an absent/unreadable DEFAULT refuses typed with a
   non-zero exit naming the path — never a silent no-op. An EXPLICIT
   --ledger keeps the historical named best-effort degrade (regression
   pin, the existing suite pins that contract).
3. Valid ref_price behavior is unchanged (regression pin).

Offline only: fakes, never the live socket, never the live broker.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _sub in ("src/forex_bot", "src", "scripts/ops"):
    _p = str(_REPO_ROOT / _sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import position_sl_watchdog as watchdog  # noqa: E402
import remediate_position_sl as remed  # noqa: E402
import verify_position_sl as verifier  # noqa: E402
from ctrader_broker.errors import BrokerProtocolError  # noqa: E402

LIVE_LEDGER = Path(
    "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
)
DEAD_LEDGER = _REPO_ROOT / "runs" / "tft-real-20261124" / "tft_trade_v1.jsonl"


class FakeBrokerClient:
    """Minimal broker IPC fake — positions() only, offline."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def positions(self) -> dict:
        return {"positions": self._rows, "as_of": "2026-12-13T19:00:00Z"}


def naked_row(pid: int = 310498498) -> dict:
    return {
        "position_id": pid,
        "symbol": "XAUUSD",
        "side": "sell",
        "sl": None,
        "tp": None,
        "entry_price": 2700.0,
        "volume_lots": 0.01,
        "unrealized_pnl": -12.0,
    }


def protected_row(pid: int = 310505169) -> dict:
    row = naked_row(pid)
    row["sl"] = 2705.0
    return row


# ── 1. Default data-path pins (enumerate + pin every implicit default) ────


@pytest.mark.parametrize("module", [remed, verifier, watchdog])
def test_default_ledger_is_live_services_absolute_path(module) -> None:
    """All three scripts' implicit default resolves to the live services
    ledger (absolute-anchor rule), not the dead runs/tft-real-20261124
    file."""
    assert module.DEFAULT_LEDGER == LIVE_LEDGER
    assert module.DEFAULT_LEDGER.is_absolute()
    assert str(DEAD_LEDGER) not in str(module.DEFAULT_LEDGER)


def test_default_ledger_distinct_from_other_default_paths() -> None:
    """The ledger is the only IMPLICIT INPUT data default; config/alerts/
    events defaults are outputs or an OFF-fail-closed config and must not
    alias the ledger."""
    assert remed.DEFAULT_CONFIG != remed.DEFAULT_LEDGER
    assert remed.DEFAULT_ALERTS != remed.DEFAULT_LEDGER
    assert verifier.DEFAULT_EVENTS != verifier.DEFAULT_LEDGER
    assert watchdog.DEFAULT_ALERTS != watchdog.DEFAULT_LEDGER


# ── 2. Folded defect: no live price reference → typed refusal ────────────


def test_compute_target_sl_refuses_none_ref_typed() -> None:
    with pytest.raises(remed.NoPriceReferenceError) as ei:
        remed.compute_target_sl("sell", None, 2705.0, 20.0)  # type: ignore[arg-type]
    assert ei.value.error_code == "E_NO_PRICE_REF"
    assert "ref_price" in str(ei.value)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, True])
def test_compute_target_sl_refuses_non_finite_ref_typed(bad) -> None:
    with pytest.raises(remed.NoPriceReferenceError):
        remed.compute_target_sl("buy", bad, 1.09, 20.0)


def test_build_plan_no_price_reference_names_position_and_cause(
    monkeypatch,
) -> None:
    """The 2026-12-13 repro: real symbol, feed serves nothing → typed
    refusal naming the position and the cause, never TypeError."""
    client = FakeBrokerClient([naked_row(310498498)])

    def dead_feed(_client, _symbol, _timeout, *_a, **_k):
        raise RuntimeError("no recent M1 bars served")

    monkeypatch.setattr(remed, "current_price_reference", dead_feed)
    with pytest.raises(remed.NoPriceReferenceError) as ei:
        remed.build_plan(
            client,
            310498498,
            ledger_path=Path("/nonexistent/a10f24b3.jsonl"),
            cap_bps=20.0,
            timeout_s=30.0,
        )
    msg = str(ei.value)
    assert "310498498" in msg
    assert "no live price reference" in msg


def test_run_manual_mode_no_price_ref_exits_nonzero_typed(
    monkeypatch, capsys,
) -> None:
    """run() exit path: manual mode with an unresolvable price exits
    non-zero with a message naming position + cause (offline simulated
    markets-closed input)."""
    monkeypatch.setattr(
        remed, "BrokerClient",
        lambda *_a, **_k: FakeBrokerClient([naked_row(310505169)]),
    )

    def dead_feed(_client, _symbol, _timeout, *_a, **_k):
        raise RuntimeError("no recent M1 bars served")

    monkeypatch.setattr(remed, "current_price_reference", dead_feed)
    import io

    out, err = io.StringIO(), io.StringIO()
    rc = remed.run(
        ["--position-id", "310505169", "--mode", "manual"],
        out=out,
    )
    err_text = capsys.readouterr().err
    assert rc == 4
    assert "E_NO_PRICE_REF" in err_text
    assert "310505169" in err_text


# ── 3. Regression pin: valid ref_price behavior unchanged ────────────────


def test_compute_target_sl_valid_ref_unchanged() -> None:
    assert remed.compute_target_sl("buy", 1.10, 1.09, 20.0) == (
        1.09,
        "intended_still_protective",
    )
    assert remed.compute_target_sl("sell", 1.10, 1.11, 20.0) == (
        1.11,
        "intended_still_protective",
    )
    target, basis = remed.compute_target_sl("buy", 1.10, None, 20.0)
    assert basis == "market_cap_beyond_current"
    assert math.isclose(target, 1.10 * (1.0 - 20.0 / 10_000.0))


def test_build_plan_valid_ref_price_plan_unchanged(monkeypatch) -> None:
    client = FakeBrokerClient([naked_row(310498498)])
    monkeypatch.setattr(
        remed, "current_price_reference",
        lambda *_a, **_k: (2700.0, int(datetime.now(timezone.utc).timestamp())),
    )
    plan = remed.build_plan(
        client,
        310498498,
        ledger_path=Path("/nonexistent/a10f24b3.jsonl"),
        cap_bps=20.0,
        timeout_s=30.0,
    )
    assert plan["action"] == "amend"
    assert plan["ref_price"] == 2700.0
    assert plan["target_basis"] == "market_cap_beyond_current"
    assert math.isclose(plan["target_sl"], 2700.0 * (1.0 + 20.0 / 10_000.0))


# ── 4. Dead/absent DEFAULT data → typed fail-closed refusal ──────────────


def test_verify_default_ledger_absent_refuses_typed_exit_5(
    monkeypatch, tmp_path, capsys
) -> None:
    missing = tmp_path / "dead-default.jsonl"
    monkeypatch.setattr(verifier, "DEFAULT_LEDGER", missing)
    import io

    out, err = io.StringIO(), io.StringIO()
    rc = verifier.run(
        ["--no-events"], out=out, client=FakeBrokerClient([protected_row()])
    )
    err_text = capsys.readouterr().err
    assert rc == 5
    assert "E_LEDGER_UNAVAILABLE" in err_text
    assert str(missing) in err_text


def test_verify_explicit_missing_ledger_keeps_named_degrade(
    monkeypatch, tmp_path
) -> None:
    """Regression pin: EXPLICIT --ledger keeps best-effort degrade."""
    import io

    out = io.StringIO()
    rc = verifier.run(
        ["--ledger", str(tmp_path / "nope.jsonl"), "--no-events"],
        out=out,
        client=FakeBrokerClient([protected_row()]),
    )
    assert rc == 0
    assert "UNAVAILABLE" in out.getvalue()


def test_watchdog_default_ledger_absent_alerts_and_exits_5(
    monkeypatch, tmp_path, capsys
) -> None:
    missing = tmp_path / "dead-default.jsonl"
    alerts = tmp_path / "alerts.jsonl"
    monkeypatch.setattr(watchdog, "DEFAULT_LEDGER", missing)
    monkeypatch.setattr(
        watchdog, "BrokerClient",
        lambda *_a, **_k: FakeBrokerClient([protected_row()]),
    )
    import io

    out, err = io.StringIO(), io.StringIO()
    rc = watchdog.run(["--alerts", str(alerts)], out=out)
    err_text = capsys.readouterr().err
    assert rc == 5
    assert "E_LEDGER_UNAVAILABLE" in err_text
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    hit = [r for r in rows
           if r["category"] == "position_sl_watchdog_ledger_unavailable"]
    assert len(hit) == 1
    assert hit[0]["severity"] == "HIGH"
    assert str(missing) in hit[0]["error"]


def test_watchdog_explicit_missing_ledger_keeps_named_degrade(tmp_path) -> None:
    """Regression pin: explicit ledger path keeps the historical degrade."""
    import io

    out = io.StringIO()
    rc = watchdog.sweep(
        FakeBrokerClient([protected_row()]),
        alerts_path=tmp_path / "alerts.jsonl",
        ledger_path=tmp_path / "no-ledger.jsonl",
        daily_cap_ccy=None,
        out=out,
        ledger_strict=False,
    )
    assert rc == 0
    assert "UNAVAILABLE" in out.getvalue()


def test_remediate_default_ledger_absent_refuses_typed(
    monkeypatch, tmp_path, capsys
) -> None:
    missing = tmp_path / "dead-default.jsonl"
    monkeypatch.setattr(remed, "DEFAULT_LEDGER", missing)
    monkeypatch.setattr(
        remed, "BrokerClient",
        lambda *_a, **_k: FakeBrokerClient([naked_row(310498498)]),
    )
    monkeypatch.setattr(
        remed, "current_price_reference",
        lambda *_a, **_k: (2700.0, int(datetime.now(timezone.utc).timestamp())),
    )
    import io

    out, err = io.StringIO(), io.StringIO()
    rc = remed.run(["--position-id", "310498498", "--mode", "manual"],
                   out=out)
    err_text = capsys.readouterr().err
    assert rc == 4
    assert str(missing) in err_text
    assert "fail-closed" in err_text


def test_remediate_explicit_missing_ledger_keeps_best_effort(
    monkeypatch,
) -> None:
    """Regression pin: explicit ledger keeps the named best-effort degrade
    (plan still builds entry-only, intended_sl=None)."""
    client = FakeBrokerClient([naked_row(310498498)])
    monkeypatch.setattr(
        remed, "current_price_reference",
        lambda *_a, **_k: (2700.0, int(datetime.now(timezone.utc).timestamp())),
    )
    plan = remed.build_plan(
        client,
        310498498,
        ledger_path=Path("/nonexistent/a10f24b3.jsonl"),
        cap_bps=20.0,
        timeout_s=30.0,
        ledger_strict=False,
    )
    assert plan["intended_sl"] is None
    assert plan["action"] == "amend"
