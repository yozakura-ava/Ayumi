"""Targeted regression tests for card 14cd9f40 — drain_trendbars tail-anchored paging.

The live broker (ProtoOAGetTrendbarsReq, count-capped) is TAIL-ANCHORED:
each fetch-trendbars request serves the NEWEST <=limit bars of the
requested window (measured 2026-11-25, corpus drain card d3076ead;
re-probed 2026-11-28 through the EXISTING IPC session). The frozen
forward-cursor convenience walk therefore leaves the older range of a
wide window unserved. These tests pin the anchor-corrected BACKWARD walk
(``backward_paged_fetch``) plus the contiguity assertion, using a fixture
page server (``TailAnchoredPageServer``) that emulates the observed
broker semantics exactly. Pure logic — no DB, no live connection.
"""

from __future__ import annotations

import os
import sys

import pytest

WORKTREE = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(WORKTREE, "scripts"))
sys.path.insert(0, os.path.join(WORKTREE, "src", "forex_bot"))

from ctrader_broker.errors import BrokerProtocolError  # noqa: E402
from drain_trendbars import (  # noqa: E402
    TIMEFRAME_SECONDS,
    assert_contiguous,
    backward_paged_fetch,
    contiguous_gaps,
)

TF = 900  # M15


def bar(ts: int) -> dict:
    return {"ts": ts, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
            "volume": 0.0}


class TailAnchoredPageServer:
    """Fixture fetch-trendbars server with the observed tail-anchored contract.

    Serves the NEWEST <=limit bars of [start_ts, end_ts] from its history
    floor — a forward-cursor walk against this server silently drops the
    older window range (the card's defect); a correct walk must page
    backward.
    """

    method = "fetch-trendbars"

    def __init__(self, history: list[int], floor_ts: int):
        self.history = sorted(history)
        self.floor_ts = floor_ts          # broker history floor (inclusive)
        self.requests: list[dict] = []

    def request(self, method: str, params: dict) -> dict:
        assert method == self.method
        self.requests.append(dict(params))
        start = int(params["start_ts"])
        end = int(params["end_ts"])
        limit = int(params["limit"])
        served = [ts for ts in self.history
                  if start <= ts <= min(end, max(end, start))
                  and ts >= self.floor_ts]
        newest = served[-limit:] if limit else served
        return {"bars": [bar(ts) for ts in newest], "count": len(newest)}


class TestBackwardPagedFetchWideWindow:
    def test_multi_page_window_drains_full_range(self):
        """AC2/AC3 core regression: wide window spanning 3 pages drains the
        ENTIRE range, oldest bar included (forward walk would drop 2 pages)."""
        start, end = 100 * TF, (100 + 1249) * TF  # 1250 bars, page_limit 500
        server = TailAnchoredPageServer(
            list(range(start, end + 1, TF)), floor_ts=start)
        result = backward_paged_fetch(
            server, "EURUSD", "M15", start, end, page_limit=500, pacing_s=0.0)
        assert result["count"] == 1250
        assert result["bars"][0]["ts"] == start           # oldest served
        assert result["bars"][-1]["ts"] == end            # newest served
        assert result["pages"] == 3
        assert result["unserved_head"] is None            # nothing missing
        # every cursor page must be disjoint and backward-stepping
        ends = [int(r["end_ts"]) for r in server.requests]
        assert ends == sorted(ends, reverse=True)

    def test_backward_matches_full_history_byte_for_byte(self):
        start, end = 0, 499 * TF  # exactly one page
        server = TailAnchoredPageServer(list(range(start, end + 1, TF)),
                                        floor_ts=start)
        result = backward_paged_fetch(
            server, "EURUSD", "M15", start, end, page_limit=500, pacing_s=0.0)
        assert result["count"] == 500
        assert [b["ts"] for b in result["bars"]] == \
            list(range(start, end + 1, TF))
        assert result["pages"] == 1


class TestHonestEmptyHead:
    def test_history_floor_recorded_not_fabricated(self):
        start, end = 0, 1000 * TF
        floor = 400 * TF  # broker only has bars from here
        server = TailAnchoredPageServer(
            list(range(floor, end + 1, TF)), floor_ts=floor)
        result = backward_paged_fetch(
            server, "EURUSD", "M15", start, end, page_limit=500, pacing_s=0.0)
        assert result["count"] == 601
        assert result["unserved_head"] == [start, floor - TF]
        assert result["bars"][0]["ts"] == floor


class TestContiguityAssertion:
    def test_internal_gap_fails_loudly_naming_range(self):
        """Edge case: server returns fewer bars than the window implies
        (mid-window outage) — the assertion must raise with a diagnostic
        naming the missing range, never silently accept."""
        bars = [bar(ts) for ts in range(0, 10 * TF, TF)]
        bars += [bar(ts) for ts in range(20 * TF, 30 * TF, TF)]  # 10-bar gap
        with pytest.raises(BrokerProtocolError) as exc:
            assert_contiguous(bars, "M15")
        msg = str(exc.value)
        assert "not contiguous" in msg
        assert f"[{10 * TF}..{19 * TF}]" in msg  # missing range named

    def test_overlap_is_also_a_defect(self):
        bars = [bar(0), bar(TF), bar(TF)]  # duplicate/overlap
        assert contiguous_gaps(bars, "M15") == [(TF, 2 * TF - 1)]

    def test_perfect_window_passes(self):
        bars = [bar(ts) for ts in range(0, 50 * TF, TF)]
        assert_contiguous(bars, "M15")  # no raise


class TestForwardWalkWouldFail:
    def test_forward_cursor_on_this_server_loses_bars(self):
        """Pin the defect the fix removes: a naive forward walk (client
        convenience) against the tail-anchored server consumes its page
        budget on the newest bars and never serves the older range."""
        start, end = 0, 1249 * TF
        server = TailAnchoredPageServer(
            list(range(start, end + 1, TF)), floor_ts=start)
        served: list[int] = []
        cursor = start
        for _ in range(3):  # same 3-page budget the backward walk uses
            page = server.request("fetch-trendbars", {
                "symbol": "EURUSD", "timeframe": "M15",
                "start_ts": cursor, "end_ts": end, "limit": 500})
            if not page["bars"]:
                break
            served.extend(b["ts"] for b in page["bars"])
            cursor = page["bars"][-1]["ts"] + TF  # forward next_start_ts
        assert len(served) == 500          # oldest 1000 bars never served
        assert min(served) == 750 * TF
