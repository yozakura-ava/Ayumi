import json, subprocess, sys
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
