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
