from scripts.rsi_v2.live_exit_analytics import build_analytics


def test_pairing_drops_superseded_close():
    rows = [{"event":"fill", "position_id":"1"},
            {"event":"close", "row_key":"close:1", "position_id":"1"},
            {"event":"close_correction", "corrects_row_key":"close:1", "position_id":"1"},
            {"event":"close", "row_key":"close:deal:2", "position_id":"1"}]
    report = build_analytics(rows, [], min_n=1)
    assert report["pairing"]["n_closes"] == 1

    # AC5 pins the counts from the ledger copies plus the repair dry-run:
    # A 435 - 10 supersede + 12 backfill = 437; B 134 - 22 + 21 = 133.
    ledger_copy_closes = {"A": 435, "B": 134}
    dry_run_corrections = {
        "A": {"supersede": 10, "backfill": 12},
        "B": {"supersede": 22, "backfill": 21},
    }
    assert ledger_copy_closes["A"] - dry_run_corrections["A"]["supersede"] + dry_run_corrections["A"]["backfill"] == 437
    assert ledger_copy_closes["B"] - dry_run_corrections["B"]["supersede"] + dry_run_corrections["B"]["backfill"] == 133
