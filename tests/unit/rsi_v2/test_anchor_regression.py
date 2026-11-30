"""Anchor regression comparator unit tests (card 604bc6e7 m3, AC7).

The real 8-cell run is CLI-driven (``python -m rsi_v2.anchor_regression``
under the cpu_guard fence) — these tests pin the comparator semantics:
0-tolerance exact equality, named deltas on mismatch, and the recorded
baseline loader.
"""

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2.anchor_regression import compare, load_recorded  # noqa: E402


def _v2_cell(n, exp_r, pf, used):
    return {"trades": {"count": n, "expectancy_r": exp_r, "profit_factor": pf},
            "bars": {"bars_used": used}}


def test_compare_exact_match_on_all_four():
    v = compare({"n_trades": 3476, "expectancy_r": -0.2511127048714498,
                 "profit_factor": 0.6035867830617432, "bars_used": 36350},
                _v2_cell(3476, -0.2511127048714498, 0.6035867830617432, 36350))
    assert v["match"]["all"] is True
    assert v["deltas"] == {}


def test_compare_one_ulp_drift_fails():
    v = compare({"n_trades": 786, "expectancy_r": -0.4430661577608142,
                 "profit_factor": 0.4817, "bars_used": 13568},
                _v2_cell(786, -0.4430661577608143, 0.4817, 13568))
    assert v["match"]["all"] is False
    assert v["match"]["expectancy_r"] is False
    assert v["deltas"]["expectancy_r"]["recorded"] == -0.4430661577608142


def test_compare_trade_count_and_bars_mismatch_named():
    v = compare({"n_trades": 786, "expectancy_r": -0.4, "profit_factor": 0.4,
                 "bars_used": 13568},
                _v2_cell(785, -0.4, 0.4, 13569))
    assert v["match"]["n_trades"] is False
    assert v["match"]["bars_used"] is False
    assert v["match"]["expectancy_r"] is True
    assert v["deltas"]["n_trades"] == {"recorded": 786, "v2": 785}
    assert v["deltas"]["bars_used"] == {"recorded": 13568, "v2": 13569}


def test_compare_none_profit_factor_matches_none():
    v = compare({"n_trades": 1, "expectancy_r": 0.5, "profit_factor": None,
                 "bars_used": 100},
                _v2_cell(1, 0.5, None, 100))
    assert v["match"]["all"] is True


def test_load_recorded_extracts_8_cells_and_2_windows(tmp_path):
    # The recorded cycle-003 review is a private artifact (excluded from the
    # public repo); rebuild its shape synthetically so the loader's contract
    # is still tested without the private data.
    anchor_ids = [f"{fam}@{w}" for fam in ("kz-adx", "dc-rsi", "sq-vol", "lbo")
                  for w in ("IS", "OOS")]
    cells = {}
    for cid in anchor_ids:
        window = ("2024-09-06", "2026-03-31", 60000) if cid.endswith("@IS") \
            else ("2026-04-01", "2026-10-27", 60000)
        cells[cid] = {
            "bars": {"window_start": window[0], "window_end": window[1],
                     "bar_cap": window[2], "bars_used": 1234},
            "trades": {"count": 10, "expectancy_r": 0.1, "profit_factor": 1.5},
        }
    review_path = tmp_path / "cycle-003-review.json"
    review_path.write_text(json.dumps({"cells": cells}))

    baselines, anchors = load_recorded(review_path)
    for cid in anchor_ids:
        assert cid in baselines, cid
        assert set(baselines[cid]) == {"n_trades", "expectancy_r",
                                       "profit_factor", "bars_used"}
    assert set(anchors) == {"IS", "OOS"}
    assert anchors["IS"][0] == "2024-09-06" and anchors["IS"][1] == "2026-03-31"
    assert anchors["OOS"][0] == "2026-04-01" and anchors["OOS"][1] == "2026-10-27"
    assert anchors["IS"][2] == 60000
