from src.forex_bot.adapters.ctrader.deal_store import ledger_ref, load_ledger_index


def test_correction_is_not_latest_ledger_reference():
    rows = [{"event":"fill", "row_key":"fill:1", "position_id":"1", "cell_id":"old"},
            {"event":"close", "row_key":"close:1", "position_id":"1", "cell_id":"old", "exit_reason":"tp"},
            {"event":"close_correction", "corrects_row_key":"close:1", "position_id":"1"},
            {"event":"close", "row_key":"close:deal:9", "position_id":"1", "cell_id":"new", "exit_reason":"sl"}]
    assert ledger_ref(rows)["exit_reason"] == "sl"


def test_index_projects_corrections_and_keeps_backfill():
    """The guard is load_ledger_index's correction projection, not cosmetic."""
    import json
    from pathlib import Path

    path = Path(__file__).with_name("_tmp-ledger-guard.jsonl")
    try:
        rows = [
            {"event": "close", "row_key": "close:1", "position_id": "1",
             "cell_id": "old", "outcome_r": 99},
            {"event": "close_correction", "corrects_row_key": "close:1",
             "position_id": "1"},
            {"event": "close", "row_key": "close:deal:9", "position_id": "1",
             "cell_id": "new", "outcome_r": 2},
            {"event": "outcome_r_correction", "corrects_row_key": "close:deal:9",
             "position_id": "1", "outcome_r": 3},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        indexed = load_ledger_index(str(path))["1"]
        assert [r["row_key"] for r in indexed] == ["close:deal:9"]
        assert indexed[0]["outcome_r"] == 3
        assert all(r.get("event") not in {"close_correction", "outcome_r_correction"}
                   for r in indexed)
    finally:
        path.unlink(missing_ok=True)
