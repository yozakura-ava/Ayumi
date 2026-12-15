"""Unit tests: scorecard intrabar ambiguity band (card 93b3ef3a).

Band semantics (report-only): point = booked expectancy; floor keeps every
``sl_first`` booking as booked (stop-first, the production worst case);
ceiling re-books every ``sl_first`` booking target-first at the trade's
target result. UNDECIDED iff floor < 0 < ceiling (floor == 0 is not a flip).
"""


import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from rsi_v2 import scorecard as SC  # noqa: E402


def _tp_row(r=1.0, cell="c1"):
    return {"trade_id": f"{cell}/tp", "cell_id": cell, "exit_reason": "tp",
            "outcome_r": r, "outcome_r_gross": r,
            "entry_price": 100.0, "sl_price": 99.0, "tp_price": 102.0,
            "side": 1}


def _sl_first_row(r=-1.0, entry=100.0, sl=99.0, tp=102.0, side=1, cell="c1"):
    """A both-in-bar booking: booked stop-first (worst case) at the stop."""
    gross = r  # fixtures keep cost 0 unless stated
    return {"trade_id": f"{cell}/sl_first", "cell_id": cell,
            "exit_reason": "sl_first", "outcome_r": r, "outcome_r_gross": gross,
            "entry_price": entry, "sl_price": sl, "tp_price": tp, "side": side}


# ---------------------------------------------------------------------------
# band math
# ---------------------------------------------------------------------------
def test_zero_sl_first_zero_width_band():
    band = SC.ambiguity_band([_tp_row(1.0), _tp_row(-0.5)])
    assert band["status"] == "ok"
    assert band["n_sl_first"] == 0
    assert band["zero_width"] is True
    assert band["expectancy_floor_r"] == band["expectancy_point_r"]
    assert band["expectancy_point_r"] == band["expectancy_ceiling_r"]
    assert band["band_width_r"] == 0.0


def test_point_is_booked_expectancy():
    band = SC.ambiguity_band([_tp_row(1.0), _tp_row(3.0), _tp_row(-1.0)])
    assert band["expectancy_point_r"] == round((1.0 + 3.0 - 1.0) / 3, 6)


def test_ceiling_rebooks_sl_first_target_first():
    # one both-in-bar trade booked stop-first (-1 R); target-first it books
    # (102-100)/1 = +2 R gross. point = 0, ceiling = (2 + 1)/2 = 1.5.
    rows = [_sl_first_row(-1.0), _tp_row(1.0)]
    band = SC.ambiguity_band(rows)
    assert band["n_sl_first"] == 1
    assert band["expectancy_floor_r"] == 0.0
    assert band["expectancy_point_r"] == 0.0
    assert band["expectancy_ceiling_r"] == 1.5
    assert band["band_width_r"] == 1.5
    assert band["verdict"] == "DECIDED"  # floor == 0 is not a flip


def test_ceiling_stays_costed_like_the_point():
    # booked cost of 0.1 R rides the re-booking: target 2 gross -> 1.9 net.
    row = _sl_first_row(-1.1)
    row["outcome_r_gross"] = -1.0
    band = SC.ambiguity_band([row, _tp_row(1.0)])
    assert band["expectancy_ceiling_r"] == round((1.9 + 1.0) / 2, 6)


def test_unrebookable_sl_first_keeps_booked_and_is_counted():
    row = _sl_first_row(-1.0)
    del row["entry_price"], row["sl_price"], row["tp_price"]
    band = SC.ambiguity_band([row, _tp_row(1.0)])
    assert band["n_sl_first_unrebooked"] == 1
    assert band["expectancy_ceiling_r"] == band["expectancy_point_r"]


def test_partial_ceiling_is_named_in_the_note():
    # AC5 (rework r1): with unrebookable rows the note must say the ceiling
    # is PARTIAL and name the count; with none, the note is unchanged.
    bad = _sl_first_row(-1.0)
    del bad["entry_price"], bad["sl_price"], bad["tp_price"]
    band = SC.ambiguity_band([bad, _sl_first_row(-1.0), _tp_row(1.0)])
    assert band["n_sl_first_unrebooked"] == 1
    assert band["n_sl_first"] == 2
    assert band["basis_note"].startswith(
        "ceiling PARTIAL: 1 of 2 sl_first booking(s)")
    clean = SC.ambiguity_band([_sl_first_row(-1.0), _tp_row(1.0)])
    assert clean["n_sl_first_unrebooked"] == 0
    assert clean["basis_note"] == SC._CELL_EXPECTANCY_NOTE
    assert not clean["basis_note"].startswith("ceiling PARTIAL")


def test_explicit_target_r_override_wins():
    row = _sl_first_row(-1.0)
    row["target_r"] = 5.0
    band = SC.ambiguity_band([row, _tp_row(1.0)])
    assert band["expectancy_ceiling_r"] == 3.0


def test_empty_set_is_insufficient():
    assert SC.ambiguity_band([])["status"] == "insufficient"
    assert SC.ambiguity_band(None)["status"] == "insufficient"


def test_row_without_booked_r_is_insufficient_never_guessed():
    row = _tp_row(1.0)
    del row["outcome_r"]
    assert SC.ambiguity_band([row])["status"] == "insufficient"


# ---------------------------------------------------------------------------
# UNDECIDED label
# ---------------------------------------------------------------------------
def test_sign_flip_is_labelled_undecided():
    # two stop-first bookings (-1 each) + one loser (-2): point < 0, but
    # re-booked target-first the two ambiguous trades win: ceiling > 0.
    rows = [_sl_first_row(-1.0), _sl_first_row(-1.0, cell="c1x"), _tp_row(-2.0)]
    band = SC.ambiguity_band(rows)
    assert band["expectancy_floor_r"] < 0
    assert band["expectancy_ceiling_r"] > 0
    assert band["verdict"] == "UNDECIDED"


def test_floor_exactly_zero_is_not_a_flip_not_labelled():
    # rule 31(a), lower edge: floor == 0 exactly -> DECIDED, never UNDECIDED.
    rows = [_sl_first_row(-1.0), _tp_row(1.0)]
    band = SC.ambiguity_band(rows)
    assert band["expectancy_floor_r"] == 0.0
    assert band["expectancy_ceiling_r"] > 0
    assert band["verdict"] == "DECIDED"


def test_floor_just_below_zero_is_labelled():
    # rule 31(a), just past the edge: floor == -0.05 -> UNDECIDED.
    rows = [_sl_first_row(-1.0), _tp_row(0.9)]
    band = SC.ambiguity_band(rows)
    assert band["expectancy_floor_r"] == -0.05
    assert band["expectancy_ceiling_r"] > 0
    assert band["verdict"] == "UNDECIDED"


def test_one_sl_first_band_width_equals_rebooked_difference():
    # rule 31(b), re-derived: under consistent worst-case booking floor equals
    # point (the booked sl_first value IS the stop-first value), and ceiling
    # sits ABOVE point by exactly the booking's re-booked difference / n.
    # (The manifest's symmetric "floor below point" premise is not derivable
    # on consistently booked data — see the card postmortem.)
    booked = -1.0
    target = 2.0
    rows = [_sl_first_row(booked), _tp_row(1.0), _tp_row(0.5)]
    band = SC.ambiguity_band(rows)
    n = band["n_trades"]
    assert band["expectancy_floor_r"] == band["expectancy_point_r"]
    assert band["expectancy_ceiling_r"] == round(
        band["expectancy_point_r"] + (target - booked) / n, 6)


# ---------------------------------------------------------------------------
# per-cell grouping + scorecard integration
# ---------------------------------------------------------------------------
def test_cells_expectancy_rows_group_by_cell():
    rows = [_tp_row(1.0, cell="c2"), _sl_first_row(-1.0, cell="c1"),
            _tp_row(2.0, cell="c1")]
    out = SC.cells_expectancy_rows(rows)
    assert [r["cell_id"] for r in out] == ["c1", "c2"]  # sorted, one per cell
    c1 = out[0]
    assert c1["n_sl_first"] == 1
    assert c1["expectancy_ceiling_r"] == round((2.0 + 2.0) / 2, 6)


def test_cells_expectancy_rows_empty_is_empty_list():
    assert SC.cells_expectancy_rows([]) == []
    assert SC.cells_expectancy_rows(None) == []


def test_cells_block_carries_expectancy_band_rows():
    tft_rows = [_sl_first_row(-1.0), _tp_row(1.0)]
    block = SC._cells_block({"cells_tested": 40, "qualifiers": 7}, tft_rows)
    assert block["status"] == "ok"
    sub = block["cells_expectancy"]
    assert sub["status"] == "ok"
    assert len(sub["rows"]) == 1
    row = sub["rows"][0]
    assert row["cell_id"] == "c1"
    # AC1: zero sl_first -> zero-width band, beside the expectancy row
    zero = SC._cells_block({"cells_tested": 40, "qualifiers": 7},
                           [_tp_row(1.0)])["cells_expectancy"]
    assert zero["rows"][0]["zero_width"] is True
    assert zero["rows"][0]["expectancy_floor_r"] == \
        zero["rows"][0]["expectancy_ceiling_r"]


def test_cells_block_without_rows_reports_insufficient_band():
    block = SC._cells_block({"cells_tested": 40, "qualifiers": 7}, None)
    assert block["cells_expectancy"]["status"] == "insufficient"
    empty = SC._cells_block({"cells_tested": 40, "qualifiers": 7}, [])
    assert empty["cells_expectancy"]["status"] == "insufficient"


def test_cells_block_insufficient_denominator_still_carries_band():
    # the band is report-only: it survives even when the denominator is absent
    block = SC._cells_block(None, [_sl_first_row(-1.0), _tp_row(1.0)])
    assert block["status"] == "insufficient"
    assert block["cells_expectancy"]["status"] == "ok"


def test_build_scorecard_tft_rows_land_in_cells_block():
    card = SC.build_scorecard(
        cycle_id="cyc", run_id="run", code_commit="deadbeef",
        ledger_rows=None, cells_report={"cells_tested": 1, "qualifiers": 1},
        tft_rows=[_sl_first_row(-1.0), _tp_row(1.0)])
    sub = card["cells"]["cells_expectancy"]
    assert sub["status"] == "ok"
    assert sub["rows"][0]["verdict"] == "DECIDED"


def test_band_is_pure_over_repeated_calls():
    rows = [_sl_first_row(-1.0), _tp_row(1.0)]
    first = SC.ambiguity_band(rows)
    second = SC.ambiguity_band(rows)
    assert first == second
    assert rows[0]["outcome_r"] == -1.0  # inputs untouched
