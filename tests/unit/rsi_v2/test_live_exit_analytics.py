"""Tests for live_exit_analytics.py (card ce9c7be2, PartB-3).

Fake ledger streams only — the module is read-only and never touches
live services or broker wires.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from rsi_v2.live_exit_analytics import (  # noqa: E402
    EXIT_ANALYTICS_SCHEMA,
    INSUFFICIENT,
    build_analytics,
    group_metrics,
    mask_ids,
    pair_trades,
    read_ledger,
)


def _fill(pid, *, family="f1", cell="live:s1@a", session="asia", regime=None,
          sizing="static", entry_ts="2026-11-25T01:00:00+00:00", risk=100.0):
    return {
        "event": "fill",
        "position_id": pid,
        "family": family,
        "cell_id": cell,
        "session_at_entry": session,
        "entry_ts": entry_ts,
        "risk_amount": risk,
        "features": {"regime_label": regime, "sizing_source": sizing},
    }

def _close(pid, *, r=1.5, reason="tp", mfe=None, mae=None,
           exit_ts="2026-11-25T03:00:00+00:00"):
    return {
        "event": "close",
        "position_id": pid,
        "outcome_r": r,
        "exit_reason": reason,
        "mfe_r": mfe,
        "mae_r": mae,
        "exit_ts": exit_ts,
    }

def _write_ledger(tmp_path, rows, name="tft_trade_v1.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(p)

# ---------------------------------------------------------------------------
# pairing
# ---------------------------------------------------------------------------
def test_fill_close_pairing_by_position_id():
    rows = [_fill("100001"), _fill("100002"), _close("100001", r=2.0)]
    p = pair_trades(rows)
    assert len(p["fills"]) == 2
    assert len(p["closes"]) == 1
    assert len(p["paired"]) == 1
    assert p["paired"][0]["close"]["outcome_r"] == 2.0
    assert p["closes_unpaired"] == []

def test_close_without_fill_reported_not_dropped():
    rows = [_fill("100001"), _close("209999", r=1.0)]
    p = pair_trades(rows)
    assert len(p["paired"]) == 0
    assert p["closes_unpaired"] == [
        {
            "position_id": "209999",
            "reason": "no fill row in the supplied ledger roots "
            "(pre-emission position or second-account root not supplied)",
        }
    ]

# ---------------------------------------------------------------------------
# honesty rules
# ---------------------------------------------------------------------------
def test_all_null_outcome_r_reports_reason_not_zero():
    pairs = [{"fill": _fill("100001"), "close": _close("100001", r=None)}]
    m = group_metrics(pairs, min_n=30)
    assert m["win_rate"] == INSUFFICIENT
    assert "outcome_r is None" in m["outcome_r_reason"]
    assert "r_mean" not in m

def test_mfe_mae_none_reports_reason():
    pairs = [
        {"fill": _fill("100001"), "close": _close("100001", mfe=None, mae=None)},
    ]
    m = group_metrics(pairs, min_n=30)
    assert m["mfe_coverage"]["n"] == 0
    assert m["mfe_coverage"]["reason"]
    assert m["mae_coverage"]["reason"]

def test_small_split_reports_insufficient():
    rows = [_fill(str(100000 + i)) for i in range(10)]
    rows += [_close(str(100000 + i)) for i in range(10)]
    report = build_analytics(rows, [], min_n=30, ledger_paths=["fake.jsonl"])
    # 10 pairs < min 30 -> every family split is INSUFFICIENT, not a ratio
    assert report["splits"]["by_family"]["f1"] == {
        INSUFFICIENT: True,
        "n_pairs": 10,
    }

def test_malformed_lines_kept_and_reported(tmp_path):
    p = tmp_path / "led.jsonl"
    good = json.dumps(_fill("100001"))
    p.write_text(good + "\n{not json\n")
    rows, malformed = read_ledger([str(p)])
    assert len(rows) == 1
    assert len(malformed) == 1
    assert malformed[0]["line_no"] == 2
    assert "json parse error" in malformed[0]["reason"]

def test_absent_ledger_file_reported():
    rows, malformed = read_ledger(["/no/such/file.jsonl"])
    assert rows == []
    assert malformed[0]["reason"] == "file absent"

# ---------------------------------------------------------------------------
# splits + markers
# ---------------------------------------------------------------------------
def _big_ledger_rows(n=35, regime="trend", sizing="static"):
    rows = []
    for i in range(n):
        pid = str(100000 + i)
        rows.append(
            _fill(pid, family="fam", cell="live:s@a", session="asia",
                  regime=regime, sizing=sizing)
        )
        rows.append(_close(pid, r=1.0 + (i % 3), reason="tp"))
    return rows

def test_split_by_family_slot_session_regime_when_n_met():
    rows = _big_ledger_rows(35, regime="trend")
    report = build_analytics(rows, [], min_n=30, ledger_paths=["fake.jsonl"])
    assert report["schema"] == EXIT_ANALYTICS_SCHEMA
    for split in ("by_family", "by_slot", "by_session", "by_regime_label"):
        grp = report["splits"][split]
        assert len(grp) == 1
        key = "trend" if split == "by_regime_label" else list(grp)[0]
        assert grp[key]["n_pairs"] == 35
        assert isinstance(grp[key]["win_rate"], float)

def test_regime_split_none_key_when_unset():
    rows = _big_ledger_rows(35, regime=None)
    report = build_analytics(rows, [], min_n=30)
    assert report["splits"]["by_regime_label"] == {}

def test_sizing_fallback_marker_counted():
    rows = []
    for i in range(31):
        pid = str(100000 + i)
        sizing = "fallback" if i < 7 else "static"
        rows.append(_fill(pid, sizing=sizing))
        rows.append(_close(pid))
    report = build_analytics(rows, [], min_n=30)
    overall = report["overall"]
    assert overall["sizing_fallback_n"] == 7

def test_overall_metrics_when_threshold_met():
    rows = _big_ledger_rows(40)
    report = build_analytics(rows, [], min_n=30)
    o = report["overall"]
    assert o["n_pairs"] == 40
    assert 0.0 <= o["win_rate"] <= 1.0
    assert o["exit_reasons"] == {"tp": 40}
    assert o["holding_hours"]["n"] == 40
    assert o["holding_hours"]["p50"] == 2.0

# ---------------------------------------------------------------------------
# HR55 masking
# ---------------------------------------------------------------------------
def test_mask_ids_masks_six_digit_runs_in_report():
    rows = [_fill("307258590"), _close("307258590", r=1.0)]
    rows[-1]["position_id"] = "307258590"
    unpaired = pair_trades([])["closes_unpaired"]
    assert unpaired == []
    report = build_analytics(rows, [], ledger_paths=["/live/307258590/t.jsonl"])
    text = json.dumps(report)
    assert "307258590" not in text
    assert "307***" in text

def test_mask_ids_recurses():
    assert mask_ids({"a": ["1234567", "ok"]}) == {"a": ["123***", "ok"]}
    assert mask_ids("short") == "short"
    assert mask_ids(123456) == 123456  # ints untouched
