from scripts.rsi_v2.exit_ledger import active_ledger_rows, is_superseded


def test_superseded_close_is_not_active():
    rows = [{"event":"close", "row_key":"close:1"},
            {"event":"close_correction", "corrects_row_key":"close:1"},
            {"event":"close", "row_key":"close:deal:9"}]
    assert is_superseded(rows[0], rows)
    assert [r["row_key"] for r in active_ledger_rows(rows)] == ["close:deal:9"]
