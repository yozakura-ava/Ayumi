from scripts.ops.verify_position_sl import load_ledger_intents


def test_correction_does_not_replace_open_intent(tmp_path):
    p = tmp_path / "ledger.jsonl"
    p.write_text('\n'.join([
        '{"event":"fill","row_key":"fill:1","position_id":1,"sl_intended":1.2,"entry_price":1.3,"symbol":"EURUSD","status":"open"}',
        '{"event":"close","row_key":"close:1","position_id":1,"sl_intended":null,"status":"closed"}',
        '{"event":"close_correction","corrects_row_key":"close:1","position_id":1}',
    ]) + '\n')
    got = load_ledger_intents(p)
    assert got[1]["sl_intended"] == 1.2
    assert got[1]["open"] is True
