"""AME Slice C gateway tests — sole order path + reconciliation (card 279bb0e1).

REQ AME-7: broker label ``ame:<strategy_id>`` on every order; 100% of
journal rows carry strategy id + symbol + tf + ts + reason (S3, automated
check over the journal FILES). REQ AME-15: ExecutionGateway is the SOLE
order-submit path; the OpenAPI order client is unexported outside
SessionLayer/EG (no AME module references it); reconciliation loop <= 30s,
mismatch journaled P0.

SESSION GATE: mock-only, zero network, zero contact with account ACCT_SLOT_A.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import ame_execution_gateway as aegw
import ame_journal as ajrn
import ame_kill_switch as akill
import ame_risk as arisk

NOW = datetime(2026, 11, 4, 14, 0, tzinfo=timezone.utc)


def _wired(tmp_path, *, initial=10_000.0, transport=None):
    journal = ajrn.JournalBus(tmp_path)
    kill = akill.KillSwitch(tmp_path / "kill_state.json", journal=journal)
    kill.load(now=NOW)
    risk = arisk.RiskAuthority(
        initial_balance=initial, kill_switch=kill, journal=journal,
        positions_provider=lambda: 0, now=NOW,
    )
    gateway = aegw.ExecutionGateway(risk=risk, journal=journal, transport=transport)
    return gateway, risk, journal, kill


def _req(strategy_id="s1", symbol="EURUSD", tf=5, risk_fraction=0.004,
         side="buy", volume=0.1, reason="signal bar-close"):
    return aegw.OrderRequest(
        strategy_id=strategy_id, symbol=symbol, tf=tf, side=side,
        volume=volume, risk_fraction=risk_fraction, reason=reason,
    )


# ---------------------------------------------------------------------------
# Attribution (AME-7) + sole-path gating
# ---------------------------------------------------------------------------


def test_submit_labels_and_journals_order(tmp_path):
    """Every order carries label ame:<strategy_id> and a full order row."""
    seen: list[dict] = []

    def transport(payload: dict) -> dict:
        seen.append(payload)
        return {"order_id": "ord-123"}

    gateway, risk, journal, _ = _wired(tmp_path, transport=transport)
    result = gateway.submit(_req(strategy_id="kz-eurusd"), now=NOW)
    assert result["submitted"] is True
    assert result["label"] == "ame:kz-eurusd"
    assert seen and seen[0]["label"] == "ame:kz-eurusd"

    rows = journal.read_rows(ajrn.ORDERS)
    assert len(rows) == 1
    row = rows[0]
    assert row["label"] == "ame:kz-eurusd"
    assert row["order_ref"] == "ord-123"
    for key in ("strategy_id", "symbol", "tf", "ts", "reason"):
        assert row.get(key), f"order row missing {key}"
    # The fill counted against the global cap (risk bookkeeping).
    assert risk.caps_usage(now=NOW)["trades_used_today"] == 1


def test_rejected_submit_never_reaches_transport(tmp_path):
    """A risk rejection stops the order BEFORE the transport; journaled with
    the gate name (REQ AME-5)."""
    calls: list[dict] = []

    def transport(payload: dict) -> dict:
        calls.append(payload)
        return {}

    gateway, risk, journal, kill = _wired(tmp_path, transport=transport)
    risk.update_account_state(equity=9_600.0, balance=9_600.0, now=NOW)  # -4%
    # Posture A: a -4% equity latches the kill switch (>= 2.7%), so the
    # submit is halted at the FIRST gate in the check order.
    result = gateway.submit(_req(strategy_id="s1"), now=NOW)
    assert result["submitted"] is False
    assert result["gate"] == "kill_switch"
    assert kill.latched is True
    assert calls == [], "rejected order must NOT reach the transport"
    rejects = journal.read_rows(ajrn.REJECTIONS)
    assert rejects and rejects[-1]["gate"] == "kill_switch"


def test_unwired_transport_is_loud_not_silent(tmp_path):
    """Slice C ships the authority-gated path; no transport -> loud error,
    no order row (nothing happened), no risk bookkeeping."""
    gateway, risk, journal, _ = _wired(tmp_path, transport=None)
    with pytest.raises(aegw.GatewayError, match="no order transport"):
        gateway.submit(_req(), now=NOW)
    assert journal.read_rows(ajrn.ORDERS) == []
    assert risk.caps_usage(now=NOW)["trades_used_today"] == 0


def test_s3_attribution_automated_check_over_journal_files(tmp_path):
    """S3: 100% of journal rows carry strategy id + symbol + tf + ts + reason
    — verified over the FILES (not in-memory state)."""
    seen: list[dict] = []
    gateway, risk, journal, kill = _wired(
        tmp_path, transport=lambda payload: (seen.append(payload), {"order_id": "x"})[1]
    )
    gateway.submit(_req(strategy_id="s1"), now=NOW)          # allow + order
    risk.update_account_state(equity=9_600.0, balance=9_600.0, now=NOW)  # -4%
    gateway.submit(_req(strategy_id="s2"), now=NOW)          # rejection rows
    kill.evaluate(daily_loss_fraction=0.03, now=NOW)          # system row
    gateway.submit(_req(strategy_id="s3"), now=NOW)          # kill-switch gate
    violations = ajrn.s3_attribution_violations(tmp_path)
    assert violations == {}, f"S3 attribution violations: {violations}"
    # Only the pre-drop s1 order submitted; s2/s3 were gated (never reached
    # the transport — s3 would have been the kill-switch gate).
    assert len(seen) == 1 and seen[0]["label"] == "ame:s1"


# ---------------------------------------------------------------------------
# Path exclusivity (AME-15): the client is unexported
# ---------------------------------------------------------------------------


def test_sole_path_no_ame_module_references_the_order_client():
    """REQ AME-15: no AME module imports or references the cTrader order
    client. Slice E (card 3befa5e6): SessionLayer/EG are the cutover-owner
    boundary — exactly those two modules (ame_session_layer.py,
    ame_execution_gateway.py) may reference the execution-event router by
    name while composing the transport; every other AME module must not,
    and NO AME module anywhere may reference the order-client / order-
    manager modules. This guard keeps both rules true."""
    src_dir = Path(aegw.__file__).parent
    forbidden_everywhere = ("open_api_client", "order_manager",
                            "OpenApiClient", "OrderManager")
    boundary_owners = {"ame_session_layer.py", "ame_execution_gateway.py"}
    offenders: list[str] = []
    for path in sorted(src_dir.glob("ame_*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in forbidden_everywhere:
            if needle in text:
                offenders.append(f"{path.name} references {needle}")
        if path.name not in boundary_owners and "execution_event_handler" in text:
            offenders.append(f"{path.name} references execution_event_handler")
    assert offenders == [], f"order-client leaks outside SessionLayer/EG: {offenders}"


def test_gateway_module_exports_no_client_symbols():
    """The gateway surface exposes requests/decisions only — no client class
    escapes the SessionLayer/EG boundary."""
    public = {name for name in vars(aegw) if not name.startswith("_")}
    assert "OrderRequest" in public and "ExecutionGateway" in public
    assert not any("client" in name.lower() for name in public)


# ---------------------------------------------------------------------------
# Reconciliation loop (AME-15)
# ---------------------------------------------------------------------------


def test_reconciliation_mismatch_journals_p0(tmp_path):
    gateway, risk, journal, _ = _wired(tmp_path)
    snapshot = gateway.reconcile_once(lambda: 1)  # journal has 0 open orders
    assert snapshot["mismatch"] is True
    assert snapshot["broker_open_positions"] == 1
    assert snapshot["journal_open_orders"] == 0
    rejects = journal.read_rows(ajrn.REJECTIONS)
    assert rejects and rejects[-1]["severity"] == "P0"
    assert rejects[-1]["kind"] == "reconciliation_mismatch"
    assert rejects[-1]["gate"] == "reconciliation"
    for key in ("strategy_id", "symbol", "tf", "ts", "reason"):
        assert rejects[-1].get(key) is not None and rejects[-1][key] != "", (
            f"P0 row missing {key}"
        )
    # Surfaced in status (engine snapshot reads this).
    assert gateway.reconciliation_snapshot()["mismatch_count"] == 1


def test_reconciliation_match_is_clean(tmp_path):
    journal = ajrn.JournalBus(tmp_path)
    kill = akill.KillSwitch(tmp_path / "kill_state.json")
    kill.load(now=NOW)
    risk = arisk.RiskAuthority(
        initial_balance=10_000.0, kill_switch=kill, journal=journal, now=NOW,
    )
    gateway = aegw.ExecutionGateway(risk=risk, journal=journal, transport=None)
    gateway.reconcile_once(lambda: 0)
    assert gateway.reconciliation_snapshot()["mismatch"] is False
    assert journal.read_rows(ajrn.REJECTIONS) == []


def test_reconciliation_cadence_capped_at_30s(tmp_path):
    gateway, _, _, _ = _wired(tmp_path)
    gateway.start_reconciliation(
        broker_positions_provider=lambda: 0, cadence=999.0
    )
    try:
        assert gateway.reconciliation_snapshot()["cadence_seconds"] == 30.0
        assert gateway.reconciliation_snapshot()["state"] == "running"
    finally:
        gateway.stop_reconciliation()
    assert gateway.reconciliation_snapshot()["state"] == "stopped"


def test_reconciliation_loop_thread_runs_and_stops(tmp_path):
    gateway, _, _, _ = _wired(tmp_path)
    gateway.start_reconciliation(
        broker_positions_provider=lambda: 0, cadence=0.05
    )
    # Let at least one pass run, then stop cleanly (no hang).
    import time
    time.sleep(0.12)
    gateway.stop_reconciliation()
    snap = gateway.reconciliation_snapshot()
    assert snap["last_check"] is not None
    assert snap["mismatch"] is False


# ---------------------------------------------------------------------------
# Slice E transport seams (card 3befa5e6): attach_transport + registry
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_transport_registry():
    """Registry hygiene: the transport source is process-global — every test
    in this module runs with it cleared (and leaves it cleared)."""
    aegw.clear_transport_source()
    yield
    aegw.clear_transport_source()


def test_attach_transport_explicit_seam(tmp_path):
    """attach_transport wires an explicit per-instance transport; the order
    path then flows through it (journal carries its broker ref)."""
    seen: list[dict] = []
    gateway, _, journal, _ = _wired(tmp_path, transport=None)
    gateway.attach_transport(
        lambda payload: (seen.append(payload), {"order_id": "att-1"})[1]
    )
    result = gateway.submit(_req(strategy_id="s1"), now=NOW)
    assert result["submitted"] is True
    assert seen and result["response"] == {"order_id": "att-1"}
    assert journal.read_rows(ajrn.ORDERS)[-1]["order_ref"] == "att-1"


def test_registry_source_resolved_when_not_injected(tmp_path):
    """A gateway built without a transport resolves the registered source at
    first submit (Slice E SessionLayer -> EG seam)."""
    seen: list[dict] = []
    aegw.register_transport_source(
        lambda: (lambda payload: (seen.append(payload), {"order_id": "reg-1"})[1])
    )
    gateway, _, journal, _ = _wired(tmp_path, transport=None)
    result = gateway.submit(_req(strategy_id="s1"), now=NOW)
    assert result["submitted"] is True
    assert seen and result["response"] == {"order_id": "reg-1"}
    assert journal.read_rows(ajrn.ORDERS)[-1]["order_ref"] == "reg-1"


def test_injected_transport_takes_precedence_over_registry(tmp_path):
    """Resolution order: injected self._transport wins over the registry."""
    reg_seen: list[dict] = []
    inj_seen: list[dict] = []
    aegw.register_transport_source(
        lambda: (lambda payload: (reg_seen.append(payload), {"order_id": "reg"})[1])
    )
    gateway, _, _, _ = _wired(
        tmp_path,
        transport=lambda payload: (inj_seen.append(payload), {"order_id": "inj"})[1],
    )
    gateway.submit(_req(), now=NOW)
    assert inj_seen and reg_seen == [], "injected transport must win"


def test_clear_transport_source_restores_loud_error(tmp_path):
    """After clear_transport_source an un-injected gateway fails loudly with
    the verbatim Slice C message."""
    aegw.register_transport_source(lambda: None)
    aegw.clear_transport_source()
    gateway, _, _, _ = _wired(tmp_path, transport=None)
    with pytest.raises(aegw.GatewayError, match="no order transport"):
        gateway.submit(_req(), now=NOW)
