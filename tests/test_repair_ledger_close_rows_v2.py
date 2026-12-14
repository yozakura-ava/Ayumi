import json, subprocess, sys, tempfile
from pathlib import Path
ROOT=Path(__file__).parents[1]; S=ROOT/'scripts/ops/repair_ledger_close_rows_v2.py'; BASE=Path('/tmp/ayumi-restart-2026-12-14/samples')
def run(account,letter):
 p=subprocess.run([sys.executable,str(S),'--account',account,'--ledger',str(BASE/f'ledger-{letter}-tft_trade_v1-1457.jsonl'),'--deals-file',str(BASE/f'deals-{letter}-history.json')],capture_output=True,text=True,check=True)
 return json.loads(p.stdout)
def test_oracle_counts():
 assert run('46877902','A')['counts']|{} == {'supersede':10,'backfill':12,'result_correction':8,'after_snapshot':1,'rows_before':1023,'rows_after':1053}
 assert run('49738376','B')['counts']|{} == {'supersede':22,'backfill':21,'result_correction':6,'after_snapshot':0,'rows_before':233,'rows_after':282}
def test_dry_run_does_not_write():
 p=BASE/'ledger-A-tft_trade_v1-1457.jsonl'; before=p.read_bytes(); run('46877902','A'); assert p.read_bytes()==before

def test_apply_empty_plan_is_true_noop(tmp_path):
    src=BASE/'ledger-A-tft_trade_v1-1457.jsonl'; ledger=tmp_path/'ledger.jsonl'
    ledger.write_bytes(b'\n'.join(x.encode() for x in src.read_text().splitlines() if x.startswith('{')) + b'\n')
    cmd=[sys.executable,str(S),'--account','46877902','--ledger',str(ledger),'--deals-file',str(BASE/'deals-A-history.json')]
    plan=json.loads(subprocess.run(cmd,capture_output=True,text=True,check=True).stdout)
    with ledger.open('a') as f:
        f.write('\n'.join(json.dumps(x) for x in plan['corrections'])+'\n')
    sidecar=Path(str(ledger)+'.sha256'); sidecar.write_text('sentinel\n')
    before=ledger.read_bytes(); before_sidecar=sidecar.read_bytes(); before_names=set(tmp_path.iterdir())
    applied=subprocess.run(cmd+['--apply'],capture_output=True,text=True,check=True)
    assert 'nothing to apply' in applied.stdout
    assert ledger.read_bytes()==before
    assert sidecar.read_bytes()==before_sidecar
    assert set(tmp_path.iterdir())==before_names

def test_second_plan_is_noop(tmp_path):
    src=BASE/'ledger-A-tft_trade_v1-1457.jsonl'; ledger=tmp_path/'ledger.jsonl'
    # Exclude the sample capture sentinel while making a mutable copy.
    ledger.write_text('\n'.join(x for x in src.read_text().splitlines() if x.startswith('{'))+'\n')
    cmd=[sys.executable,str(S),'--account','46877902','--ledger',str(ledger),'--deals-file',str(BASE/'deals-A-history.json')]
    first=json.loads(subprocess.run(cmd,capture_output=True,text=True,check=True).stdout)
    with ledger.open('a') as f:
        f.write('\n'.join(json.dumps(x) for x in first['corrections'])+'\n')
    second=json.loads(subprocess.run(cmd,capture_output=True,text=True,check=True).stdout)
    assert second['counts']['supersede']==0
    assert second['counts']['backfill']==0
    assert second['counts']['result_correction']==0
    assert second['counts']['rows_after']==second['counts']['rows_before']

def test_unknown_account_is_rejected():
    p=subprocess.run([sys.executable,str(S),'--account','does-not-exist','--ledger',str(BASE/'ledger-A-tft_trade_v1-1457.jsonl'),'--deals-file',str(BASE/'deals-A-history.json')],capture_output=True,text=True)
    assert p.returncode != 0
    assert 'not present in ledger' in p.stderr

def test_supersede_has_plan_shape_and_broker_facts():
    row=next(x for x in run('46877902','A')['corrections'] if x['event']=='close_correction')
    assert row['supersedes'].keys()=={'line','row_key'}
    assert {'deal_id','executed_ms','price','filled_volume','close_position_detail','money_digits'} <= row['exit_ledger'].keys()

def test_backfills_preserve_source_deal_ids_and_derive_outcome_r():
    for account, letter in [('46877902','A'), ('49738376','B')]:
        planned=run(account, letter)
        deals=json.loads((BASE/f'deals-{letter}-history.json').read_text())['deals']
        by_id={str(d['deal_id']): d for d in deals}
        by_position={}
        for d in deals:
            by_position.setdefault(str(d.get('position_id')), []).append(d)
        rows=[json.loads(x) for x in (BASE/f'ledger-{letter}-tft_trade_v1-1457.jsonl').read_text().splitlines() if x.startswith('{')]
        for row in planned['corrections']:
            if not row.get('row_key','').startswith('close:deal:'):
                continue
            deal_id=str(row['row_key'].removeprefix('close:deal:'))
            assert deal_id in by_id and deal_id != 'None'
            assert row['exit_ledger']['deal_id'] == by_id[deal_id]['deal_id']
        for correction in (r for r in planned['corrections'] if r['event']=='outcome_r_correction'):
            old=rows[correction['corrects_row_line']-1]
            risk=old.get('risk_amount')
            deal=by_position[correction['position_id']][-1]
            cpd=deal.get('close_position_detail') or {}
            if risk is not None and float(risk)>0 and cpd:
                raw=sum(int(cpd.get(k,0)) for k in ('gross_profit','swap','commission'))
                pnl=round(raw*float(10 ** (-int(cpd['money_digits']))), 6)
                assert correction['outcome_r'] == pnl/float(risk)
