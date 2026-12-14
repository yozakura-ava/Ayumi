import json
from pathlib import Path
import pytest
from scripts.ops.repair_ladder_plans_from_broker import Abort, repair_one, broker_rows


def plan(pid, entry, side, volume, risk=.1):
    return {"position_id": pid, "entry_price": entry + .26, "risk_dist": risk,
            "side": side, "original_volume": volume, "remaining_volume": volume,
            "rungs_fired": [], "rung_actions": [], "pending_amend": None,
            "sl_r": None, "target_r": None, "ladder_managed": False}


def test_repair_uses_broker_entry_size_and_journal_steps():
    s=plan("310865741",161.574,"long",.77)
    b={"position_id":"310865741","volume_lots":"0.20","volume_lots_proven":True,"entry_price":"161.574","sl":"161.576","tp":"162.076","side":"BUY"}
    out,diffs=repair_one(s,b,{"original_volume":.77,"rungs":[[1,.38],[2,.19]]},"310865741")
    assert out["entry_price"]==161.574 and out["remaining_volume"]==.2
    assert out["rungs_fired"]==[0,1] and out["pending_amend"] is None
    assert any(d.startswith("entry_price") for d in diffs)


def test_rung_one_arms_target_amend_and_next_rung_state():
    s=plan("310881098",1.07631,"short",.5,risk=.001)
    b={"position_id":"310881098","volume_lots":"0.25","volume_lots_proven":True,"entry_price":"1.07631","sl":"1.07731","tp":"1.07131","side":"SELL"}
    out,_=repair_one(s,b,{"original_volume":.5,"rungs":[[1,.25]]},"310881098")
    assert out["rungs_fired"]==[0] and out["target_r"]==pytest.approx(5)
    assert out["pending_amend"]=={"sl":1.07631,"tp":1.07131,"sl_r":0.0}


def test_broker_volume_contradiction_refuses():
    s=plan("310881098",1.07631,"short",.5,risk=.001)
    b={"position_id":"310881098","volume_lots":"0.30","volume_lots_proven":True,"entry_price":"1.07631","sl":"1.07731","tp":"1.07131","side":"SELL"}
    with pytest.raises(Abort,match="contradict"):
        repair_one(s,b,{"original_volume":.5,"rungs":[[1,.25]],"journal_volume":.25},"310881098")


def test_account_capture_is_scoped(tmp_path):
    p=tmp_path/"capture.json";p.write_text(json.dumps({"account_id":123,"positions":[]}))
    with pytest.raises(Abort,match="requested"):
        broker_rows(p,"49738376")


def test_corrected_plans_tick_with_recorders_only_take_named_action():
    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG, LadderController
    rows=[]
    for pid,entry,side,vol,risk,rungs,live,sl,tp in [
        ("310865741",161.574,"long",.77,.1,[[1,.38],[2,.19]],.2,161.576,162.076),
        ("310881098",1.07631,"short",.5,.001,[[1,.25]],.25,1.07731,1.07131),
    ]:
        s=plan(pid,entry,side,vol,risk); b={"volume_lots":live,"entry_price":entry,"sl":sl,"tp":tp,"side":"BUY" if side=="long" else "SELL"}
        fixed,_=repair_one(s,b,{"original_volume":vol,"rungs":rungs},pid); rows.append(fixed)
    closes=[]; amends=[]
    c=LadderController(L1_OWNER_CONFIG,lambda *x:closes.append(x) or True,lambda *x:amends.append(x) or True,positions_accessor=lambda pid:{"310865741":.2,"310881098":.25}[str(pid)])
    assert c.restore(rows)==2
    c.reconcile_volumes({"310865741":.2,"310881098":.25},full_coverage=True)
    c.on_tick({"310865741":(161.573,161.574),"310881098":(1.07630,1.07631)})
    assert closes==[]
    assert all(str(x[0])=="310881098" for x in amends)
