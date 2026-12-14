from src.forex_bot.adapters.ctrader.deal_store import ledger_ref


def test_correction_is_not_latest_ledger_reference():
    rows = [{"event":"fill", "row_key":"fill:1", "position_id":"1", "cell_id":"old"},
            {"event":"close", "row_key":"close:1", "position_id":"1", "cell_id":"old", "exit_reason":"tp"},
            {"event":"close_correction", "corrects_row_key":"close:1", "position_id":"1"},
            {"event":"close", "row_key":"close:deal:9", "position_id":"1", "cell_id":"new", "exit_reason":"sl"}]
    assert ledger_ref(rows)["exit_reason"] == "sl"
