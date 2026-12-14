#!/usr/bin/env python3
"""Dry-run-first, append-only repair planner for Ayumi close ledgers."""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, tempfile
from datetime import datetime, timezone
from pathlib import Path

SNAPSHOT_MS=int(datetime(2026,12,14,14,57,tzinfo=timezone.utc).timestamp()*1000)
INV=Path('/home/ava-agent/.openclaw/workspace/data/ops/ayumi-ledger-repair-inventory-2026-12-14.json')

def load(path):
    with open(path,encoding='utf8') as f:
        # The captured sample has a trailing sentinel line; tolerate capture
        # markers but never silently tolerate malformed JSON records.
        return [json.loads(x) for x in f if x.strip() and x.lstrip().startswith('{')]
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
    account=str(args.account)
    # Never let an unknown account fall through to B (the old behaviour made
    # a mismatched ledger/deals pair look like a valid repair).
    ledger_accounts={str(r.get('account_id')) for r in rows if r.get('account_id') not in (None, '')}
    if account not in ledger_accounts:
        raise SystemExit(f'ERROR: account {account} is not present in ledger {args.ledger}')
    doc_account=deals_doc.get('account_id') if isinstance(deals_doc,dict) else None
    if doc_account is not None and str(doc_account)!=account:
        raise SystemExit(f'ERROR: account {account} does not match deals file account {doc_account}')
    keys={'46877902':'ledger_A_46877902','49738376':'ledger_B_49738376'}
    key=keys.get(account)
    if key is None: raise SystemExit(f'ERROR: unsupported account {account}')
    inv=json.load(open(args.inventory or INV))[key]
    existing={(str(r.get('account_id',account)),str(r.get('position_id')),str((r.get('exit_ledger') or {}).get('deal_id'))) for r in rows}
    emitted={str(r.get('row_key')) for r in rows}
    emitted_deals={str((r.get('exit_ledger') or {}).get('deal_id')) for r in rows}
    corrections=[]; after=[]
    for d in deals:
        if int(d.get('executed_ms',0) or 0)>snapshot: after.append(d); continue
    # inventory is contemporaneous evidence for false/missing classifications; broker values are still sourced below.
    false_by_line={x['line']:x for x in inv['false_rows']}
    # Import the canonical builder once; it also provides the canonical broker
    # P/L and money-digit basis used by supersede evidence.
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    from rsi_v2.exit_ledger import build_exit_row
    from rsi_v2.live_emission import LiveRunIdentity
    run=LiveRunIdentity('ledger-repair','repair',datetime.now(timezone.utc))
    deals_by_id={str(d.get('deal_id')):d for d in deals}
    deals_by_position={}
    for d in deals: deals_by_position.setdefault(str(d.get('position_id')),[]).append(d)
    covered={str(r.get('corrects_row_key')) for r in rows if r.get('event')=='close_correction'}
    covered.update(str((r.get('supersedes') or {}).get('row_key')) for r in rows if r.get('event')=='close_correction')
    covered_result={str(r.get('corrects_row_key')) for r in rows if r.get('event')=='outcome_r_correction'}
    for line, info in false_by_line.items():
        old=rows[line-1] if 1<=line<=len(rows) else {}
        target=str(info['row_key'])
        if target in covered: continue
        related=deals_by_position.get(str(info.get('position_id')),[])
        deal_id=str((old.get('exit_ledger') or {}).get('deal_id') or '')
        deal=deals_by_id.get(deal_id) or (related[0] if related else None)
        facts={}
        if deal:
            built=build_exit_row(deal,run=run,now=datetime.now(timezone.utc),reconciled=True)
            facts={'deal_id':deal.get('deal_id'),'executed_ms':deal.get('executed_ms'),'price':deal.get('execution_price'),'filled_volume':deal.get('filled_volume'),'close_position_detail':deal.get('close_position_detail'),'money_digits':deal.get('money_digits'),'realised_pnl_basis':(built.get('exit_ledger') or {}).get('realised_pnl_basis')}
        corrections.append({'event':'close_correction','row_key':f"supersede:{target}:{line}",'account_id':account,'position_id':str(info['position_id']),'supersedes':{'line':line,'row_key':target},'corrects_row_line':line,'corrects_row_key':target,'reason':'false close row; superseded append-only','broker_proof':info.get('broker_proof'),'exit_ledger':facts,'emitted_at_utc':datetime.now(timezone.utc).isoformat()})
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
        if ('close:deal:'+str(d.get('deal_id'))) in emitted or str(d.get('deal_id')) in emitted_deals: continue
        row=build_exit_row(d,run=run,now=datetime.now(timezone.utc),reconciled=True)
        # Repairs use deal identity, not the position-level emitter key.
        row['row_key']='close:deal:'+str(d.get('deal_id'))
        row['trade_id']='live/deal/'+str(d.get('deal_id'))
        row['account_id']=account
        corrections.append(row)
    # Impossible-R correction is separate and intentionally null unless row's own risk context proves it.
    for item in inv['impossible_r_rows']:
        line=item['line']; old=rows[line-1] if 1<=line<=len(rows) else {}
        valid=None
        if f"outcome-r:{line}" in emitted or str(item['row_key']) in covered_result: continue
        # Prefer the canonical broker calculation with the old row as entry
        # context; never copy an impossible stored outcome_r.
        pid=str(old.get('position_id',item.get('row_key','')).replace('close:',''))
        ds=deals_by_position.get(pid,[])
        if ds:
            ctx={k:old.get(k) for k in ('entry_ts','entry_price','sl_price','tp_price','risk_amount','symbol','direction','lots','position_id')}
            calc=build_exit_row(ds[-1],run=run,now=datetime.now(timezone.utc),entry_ctx=ctx,reconciled=True)
            valid=calc.get('outcome_r')
        corrections.append({'event':'outcome_r_correction','row_key':f"outcome-r:{line}",'account_id':account,'position_id':pid,'corrects_row_line':line,'corrects_row_key':item['row_key'],'outcome_r':valid,'outcome_r_reason':None if valid is not None else 'impossible source R; no valid position-owned risk denominator','emitted_at_utc':datetime.now(timezone.utc).isoformat()})
    stats={'supersede':sum(1 for r in corrections if r.get('event')=='close_correction' and 'supersedes' in r),'backfill':sum(1 for r in corrections if r.get('row_key','').startswith('close:deal:')),'result_correction':sum(1 for r in corrections if r.get('event')=='outcome_r_correction'),'after_snapshot':len(after),'rows_before':len(rows),'rows_after':len(rows)+len(corrections)}
    print(json.dumps({'account':account,'snapshot_ms':snapshot,'counts':stats,'after snapshot, not in this repair':[{'deal_id':d.get('deal_id'),'position_id':d.get('position_id'),'executed_ms':d.get('executed_ms')} for d in after],'corrections':corrections},sort_keys=True,default=str))
    if not args.apply:return stats
    # Applying an empty plan must be a true no-op.  In particular, do not
    # create a backup, rewrite the sidecar, or replace the ledger merely
    # because --apply was supplied.
    if not corrections:
        print('nothing to apply')
        return stats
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
