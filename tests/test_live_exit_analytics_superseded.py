from scripts.rsi_v2.live_exit_analytics import build_analytics


def test_pairing_drops_superseded_close():
    rows = [{"event":"fill", "position_id":"1"},
            {"event":"close", "row_key":"close:1", "position_id":"1"},
            {"event":"close_correction", "corrects_row_key":"close:1", "position_id":"1"},
            {"event":"close", "row_key":"close:deal:2", "position_id":"1"}]
    report = build_analytics(rows, [], min_n=1)
    assert report["pairing"]["n_closes"] == 1
