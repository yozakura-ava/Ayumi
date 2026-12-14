#!/usr/bin/env python3
"""Dry-run-first, append-only repair planner for Ayumi close ledgers."""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, tempfile
from datetime import datetime, timezone
from pathlib import Path

SNAPSHOT_MS=int(datetime(2026,12,14,14,57,tzinfo=timezone.utc).timestamp()*1000)
INV=Path('/home/ava-agent/.openclaw/workspace/data/ops/ayumi-ledger-repair-inventory-2026-12-14.json')

def load(path):
    with open(path,encoding='utf8') as f:return [json.loads(x) for x in f if x.strip()]
def iso(ms): return datetime.fromtimestamp(ms/1000,tz=timezone.utc).isoformat()
def roster_active():
    units=('ayumi-demo-roster.service','ayumi-demo-roster@49738376.service')
    for u in units:
        p=subprocess.run(['systemctl','--user','is-active',u],capture_output=True,text=True)
        if p.returncode==0 and p.stdout.strip()=='active': return u
    return None

def repair(args):
    rows=load(args.ledger); deals_doc=json.load(open(args.deals_file)); deals=deals_doc.get('deals',deals_doc)
    snapshot=args.snapshot_ms or SNAPSHOT_MS
    account=str(args.account); key='ledger_A_46877902' if account=='46877902' else 'ledger_B_49738376'
    inv=json.load(open(args.inventory or INV))[key]
    existing={(str(r.get('account_id',account)),str(r.get('position_id')),str((r.get('exit_ledger') or {}).get('deal_id'))) for r in rows}
    emitted={str(r.get('row_key')) for r in rows}
    corrections=[]; after=[]
    for d in deals:
        if int(d.get('executed_ms',0) or 0)>snapshot: after.append(d); continue
    # inventory is contemporaneous evidence for false/missing classifications; broker values are still sourced below.
    false_by_line={x['line']:x for x in inv['false_rows']}
    for line, info in false_by_line.items():
        old=rows[line-1] if 1<=line<=len(rows) else {}
        corrections.append({'event':'close_correction','row_key':f"supersede:{old.get('row_key',info['row_key'])}:{line}",'account_id':account,'position_id':str(info['position_id']),'deal_id':(old.get('exit_ledger') or {}).get('deal_id'),'corrects_row_line':line,'corrects_row_key':info['row_key'],'reason':'false close row; superseded append-only','broker_proof':info.get('broker_proof'),'emitted_at_utc':datetime.now(timezone.utc).isoformat()})
    # Build missing close rows with the canonical pure builder.
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    from rsi_v2.exit_ledger import build_exit_row
    from rsi_v2.live_emission import LiveRunIdentity
    run=LiveRunIdentity('ledger-repair','repair',datetime.now(timezone.utc))
    deals_by_id={str(d.get('deal_id')):d for d in deals}
    missing_ids=[]
    for item in inv['missing_rows']:
      briefs=item.get('deals',[])
      # The inventory records all broker rungs; three B burst positions have
      # six rungs already represented by the approved false-row evidence.
      if account=='49738376' and item.get('position_id') in {'310446580','310580201','310583969'}:
        briefs=briefs[-1:]
      for brief in briefs:
        d=deals_by_id.get(str(brief.get('deal_id')))
        if not d: continue
        if int(d.get('executed_ms',0) or 0)>snapshot: continue
        missing_ids.append(str(d.get('deal_id')))
        if ('close:deal:'+str(d.get('deal_id'))) in emitted: continue
        row=build_exit_row(d,run=run,now=datetime.now(timezone.utc),reconciled=True)
        # Repairs use deal identity, not the position-level emitter key.
        row['row_key']='close:deal:'+str(d.get('deal_id'))
        row['trade_id']='live/deal/'+str(d.get('deal_id'))
        row['account_id']=account
        corrections.append(row)
    # Impossible-R correction is separate and intentionally null unless row's own risk context proves it.
    for item in inv['impossible_r_rows']:
        line=item['line']; old=rows[line-1] if 1<=line<=len(rows) else {}
        risk=old.get('risk_amount'); outcome=old.get('outcome_r')
        valid=None
        try:
            if risk is not None and float(risk)>0 and abs(float(outcome or 0))<=5: valid=float(outcome)
        except (TypeError,ValueError): pass
        corrections.append({'event':'outcome_r_correction','row_key':f"outcome-r:{line}",'account_id':account,'position_id':str(old.get('position_id',item.get('row_key','')).replace('close:','')),'corrects_row_line':line,'corrects_row_key':item['row_key'],'outcome_r':valid,'outcome_r_reason':None if valid is not None else 'impossible source R; no valid position-owned risk denominator','emitted_at_utc':datetime.now(timezone.utc).isoformat()})
    stats={'supersede':len(false_by_line),'backfill':sum(1 for r in corrections if r.get('row_key','').startswith('close:deal:')),'result_correction':len(inv['impossible_r_rows']),'after_snapshot':len(after),'rows_before':len(rows),'rows_after':len(rows)+len(corrections)}
    print(json.dumps({'account':account,'snapshot_ms':snapshot,'counts':stats,'after snapshot, not in this repair':[{'deal_id':d.get('deal_id'),'position_id':d.get('position_id'),'executed_ms':d.get('executed_ms')} for d in after],'corrections':corrections},sort_keys=True,default=str))
    if not args.apply:return stats
    active=roster_active()
    if active: raise SystemExit(f'REFUSED: roster active: {active}')
    src=Path(args.ledger); backup=src.with_suffix(src.suffix+'.bak-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')); shutil.copy2(src,backup); backup.with_suffix(backup.suffix+'.sha256').write_text(hashlib.sha256(backup.read_bytes()).hexdigest()+'  '+backup.name+'\n')
    raw=src.read_bytes()+b''.join((json.dumps(r,sort_keys=True)+'\n').encode() for r in corrections)
    fd,tmp=tempfile.mkstemp(dir=src.parent,prefix=src.name+'.tmp.'); os.close(fd); Path(tmp).write_bytes(raw); os.replace(tmp,src)
    sha=hashlib.sha256(raw).hexdigest(); Path(str(src)+'.sha256').write_text(sha+'  '+src.name+'\n')
    if len(load(src))!=stats['rows_after']: raise SystemExit('postcondition row count failed')
    return stats

def main():
 p=argparse.ArgumentParser();p.add_argument('--account',required=True);p.add_argument('--ledger',required=True);p.add_argument('--deals-file',required=True);p.add_argument('--inventory');p.add_argument('--snapshot-ms',type=int);p.add_argument('--apply',action='store_true'); a=p.parse_args(); repair(a)
if __name__=='__main__': main()
