#!/usr/bin/env python3
"""Safely repair stale ladder plans from an account-scoped broker capture."""
from __future__ import annotations
import argparse, hashlib, json, os, re, shutil, tempfile
from datetime import datetime, timezone
from pathlib import Path
EPS=1e-9
TARGETS={"310865741","310881098"}
class Abort(Exception): pass
def sha256(p): return hashlib.sha256(p.read_bytes()).hexdigest()
def num(v,label):
    try:return float(v)
    except (TypeError,ValueError):raise Abort(f"{label} is not numeric: {v!r}")
def broker_rows(p,account):
    d=json.loads(p.read_text()); got=str(d.get("account_id",""))
    if got!=account: raise Abort(f"broker capture account {got!r} != requested {account}")
    out={}
    for r in d.get("positions") or []:
        pid=str(r.get("position_id",""))
        if not pid: raise Abort("broker capture row lacks position_id")
        if r.get("volume_lots_proven") is not True: raise Abort(f"{pid}: broker volume_lots is not proven")
        out[pid]=r
    if not out: raise Abort("broker capture has no positions")
    return out
def journal_facts(p):
    text=p.read_text()
    try:
        d=json.loads(text)
        if isinstance(d,dict) and "positions" in d:d=d["positions"]
        if isinstance(d,dict):return {str(k):v for k,v in d.items()}
        if isinstance(d,list):return {str(x["position_id"]):x for x in d}
    except json.JSONDecodeError:pass
    out={}; current=None
    for line in text.splitlines():
        m=re.search(r"(?:pid|position(?:_id)?)\s*[=:]\s*(\d+)",line)
        if m:current=m.group(1)
        if current is None:
            for pid in TARGETS:
                if pid in line:current=pid;break
        if current is None:continue
        f=out.setdefault(current,{"rungs":[]})
        m=re.search(r"opened.*?with\s+([0-9.]+)\s+lots",line,re.I)
        if m:f["original_volume"]=float(m.group(1))
        m=re.search(r"rung\s+(\d+)\s*\(([0-9.]+)\)\s+sent",line,re.I)
        if m:
            x=(int(m.group(1)),float(m.group(2)))
            if x not in f["rungs"]:f["rungs"].append(x)
        m=re.search(r"journal\s+volume\s*[=:]\s*([0-9.]+)",line,re.I)
        if m:f["journal_volume"]=float(m.group(1))
    return out
def repair_one(s,b,f,pid):
    if f is None:raise Abort(f"{pid}: no journal facts; refusing to infer steps")
    live=num(b["volume_lots"],f"{pid} broker volume")
    if live<=0:raise Abort(f"{pid}: broker volume is not positive")
    orig=num(f.get("original_volume",s.get("original_volume")),f"{pid} original volume")
    rungs=[(int(i),float(v)) for i,v in f.get("rungs",[])]
    closed=sum(v for _,v in rungs)
    if "journal_volume" in f and abs(num(f["journal_volume"],f"{pid} journal volume")-live)>EPS:raise Abort(f"{pid}: broker volume {live:g} contradicts journal volume {f['journal_volume']:g}")
    if abs(orig-(live+closed))>.021:raise Abort(f"{pid}: broker volume {live:g} + journal closes {closed:g} contradict original {orig:g}")
    side=str(b.get("side","")).lower()
    if side not in {"buy","sell"}:raise Abort(f"{pid}: invalid broker side {b.get('side')!r}")
    out=dict(s);entry=num(b["entry_price"],f"{pid} broker entry");sl=num(b["sl"],f"{pid} broker sl");tp=num(b["tp"],f"{pid} broker tp");risk=num(s.get("risk_dist"),f"{pid} risk_dist")
    target=abs(tp-entry)/risk if risk>EPS else None
    out.update(entry_price=entry,original_volume=orig,remaining_volume=live,rungs_fired=sorted(i-1 for i,_ in rungs),volume_unit="lots",target_r=target,ladder_managed=True,pending_slice=None,first_absent_ts=None,absent_reconcile_reads=0)
    actions=[]
    for i,v in rungs:actions.append({"rung":i,"r_multiple":1.0 if i==1 else 3.0,"volume_closed":v,"sl_before_r":None if i==1 else 0.0,"sl_after_r":0.0 if i==1 else 1.0,"close_reason":f"ladder_rung_{i}","source":"broker_journal"})
    out["rung_actions"]=actions;out["sl_r"]=1.0 if rungs and rungs[-1][0]>=2 else (0.0 if rungs else None)
    out["pending_amend"]={"sl":entry,"tp":tp,"sl_r":0.0} if rungs and rungs[-1][0]==1 else None
    keys=("entry_price","original_volume","remaining_volume","rungs_fired","rung_actions","target_r","pending_amend","sl_r","ladder_managed")
    return out,[f"{k}: {s.get(k)!r} -> {out.get(k)!r}" for k in keys if s.get(k)!=out.get(k)]
def main():
    ap=argparse.ArgumentParser();ap.add_argument("--account-id",required=True);ap.add_argument("--state",required=True,type=Path);ap.add_argument("--positions",required=True,type=Path);ap.add_argument("--journal",required=True,type=Path);ap.add_argument("--position-id",action="append",dest="pids");ap.add_argument("--apply",action="store_true");ap.add_argument("--backup-dir",type=Path);a=ap.parse_args()
    if a.apply and not a.backup_dir:ap.error("--apply requires --backup-dir")
    try:
        broker=broker_rows(a.positions,str(a.account_id));facts=journal_facts(a.journal);data=json.loads(a.state.read_text());snaps=data.get("snapshots") or [];chosen=set(a.pids or TARGETS);byid={str(s.get("position_id")):s for s in snaps}
        if chosen-set(byid):raise Abort(f"state missing selected position(s): {sorted(chosen-set(byid))}")
        before=sha256(a.state);repaired={};rows=[]
        for pid in sorted(chosen):
            if pid not in broker:raise Abort(f"{pid}: absent from account-scoped broker capture")
            repaired[pid],diff=repair_one(byid[pid],broker[pid],facts.get(pid),pid);rows.append((pid,diff))
    except (Abort,KeyError,json.JSONDecodeError) as e:print(f"ABORT — nothing written: {e}");return 2
    print(f"== {'APPLY' if a.apply else 'DRY RUN'} account={a.account_id} state={a.state}\nstate sha256={before} selected={len(chosen)}")
    for pid,diff in rows:print(f"  {pid}: {'; '.join(diff) if diff else 'already consistent'}")
    if not a.apply:print("DRY RUN ONLY — nothing written.");return 0
    a.backup_dir.mkdir(parents=True,exist_ok=True);backup=a.backup_dir/(a.state.name+".pre-broker-repair-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"));shutil.copy2(a.state,backup)
    if sha256(backup)!=before or sha256(a.state)!=before:raise SystemExit("ABORT — source changed during backup")
    out=dict(data);out["snapshots"]=[repaired.get(str(s["position_id"]),s) for s in snaps];fd,tmp=tempfile.mkstemp(dir=str(a.state.parent),prefix=".ladder-repair-")
    try:
        with os.fdopen(fd,"w") as fh:json.dump(out,fh,indent=2);fh.write("\n")
        os.replace(tmp,a.state)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    print(f"backup={backup} backup_sha256={sha256(backup)} output_sha256={sha256(a.state)}");return 0
if __name__=="__main__":raise SystemExit(main())
