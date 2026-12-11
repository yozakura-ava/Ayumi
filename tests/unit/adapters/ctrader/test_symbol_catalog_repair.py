"""Card a1407a58 — bounded per-symbol catalog repair + config symbol map.

Unit tests for the repair path added to ``get_open_positions`` /
``_parse_one_position`` in ``adapters/ctrader/account_state.py``:

* catalog entries that arrive WITHOUT a usable lotSize (the demo
  server's observed behavior — the a1407a58 root cause) are repaired by
  a bounded single-id ``ProtoOASymbolByIdReq`` lookup: name + lotSize
  filled, NO placeholder warning;
* when repair is exhausted (server still omits the data), the EXISTING
  loud warning fires and the legacy SYMBOL_<id> placeholder + legacy
  scale apply — no new silent fallback;
* the repair result is cached per account per session — repeated
  symbolIds trigger exactly ONE wire round-trip;
* the OPTIONAL config ``symbol_id_map`` (id -> (name, lot_size)) is
  consulted ONLY after catalog + bounded retry miss, and its use is
  loud-logged; map absent = unchanged behavior;
* the repair cache is isolated per account id.

No live connection: fake client dispatches by proto message
DESCRIPTOR name (same seam as test_account_state_lot_size.py).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from adapters.ctrader.account_state import (
    _SYMBOL_REPAIR_MAX_ATTEMPTS,
    _SYMBOL_REPAIR_CACHE,
    _SYMBOL_REPAIR_EXHAUSTED,
    get_open_positions,
)

ACCT_A = 300100101
ACCT_B = 300100202  # synthetic ids (never real accounts in tracked files)

USDJPY_SYMBOL_ID = 4  # the card's live demo case


@pytest.fixture(autouse=True)
def _fresh_repair_cache():
    """Each test starts with empty per-account repair/exhaustion state."""
    _SYMBOL_REPAIR_CACHE.clear()
    _SYMBOL_REPAIR_EXHAUSTED.clear()
    yield
    _SYMBOL_REPAIR_CACHE.clear()
    _SYMBOL_REPAIR_EXHAUSTED.clear()


def _reconcile_res(specs: list[dict]) -> SimpleNamespace:
    """Duck-typed ProtoOAReconcileRes with OPEN positions."""
    rows = []
    for spec in specs:
        td = SimpleNamespace(
            symbolId=spec["symbol_id"],
            volume=spec["volume"],
            tradeSide=1,  # BUY
            openTimestamp=1_764_500_000_000,
        )
        rows.append(
            SimpleNamespace(
                positionId=spec["position_id"],
                tradeData=td,
                positionStatus=1,  # OPEN
                price=1.05,
                stopLoss=0.0,
                takeProfit=0.0,
            )
        )
    return SimpleNamespace(payloadType=2125, position=rows)


def _symbols_list_res(entries: list[dict]) -> SimpleNamespace:
    syms = [
        SimpleNamespace(
            symbolId=e["symbol_id"], symbolName=e["name"], lotSize=e["lot_size"]
        )
        for e in entries
    ]
    return SimpleNamespace(payloadType=2118, symbol=syms)


class RepairFakeClient:
    """Fake client dispatching by DESCRIPTOR name; counts SymbolById sends.

    ``by_id_result`` is either a response namespace or an Exception
    (raised per wire failure). ``by_id_lot_size`` controls whether the
    details round-trip carries a usable lotSize.
    """

    def __init__(
        self,
        reconcile: SimpleNamespace,
        symbols_list: SimpleNamespace,
        *,
        by_id_name: str = "USDJPY",
        by_id_lot_size: int = 0,  # 0 = demo server omits it (root cause)
        by_id_result: Any = None,  # overrides the response entirely
    ) -> None:
        self._reconcile = reconcile
        self._symbols_list = symbols_list
        self._by_id_name = by_id_name
        self._by_id_lot_size = by_id_lot_size
        self._by_id_result = by_id_result
        self.symbol_by_id_sends: list[int] = []

    def send(self, message: Any, *, client_msg_id: str, timeout: float) -> Any:
        name = message.DESCRIPTOR.name
        if name == "ProtoOAReconcileReq":
            return self._reconcile
        if name == "ProtoOASymbolsListReq":
            return self._symbols_list
        if name == "ProtoOASymbolByIdReq":
            self.symbol_by_id_sends.extend(int(sid) for sid in message.symbolId)
            if isinstance(self._by_id_result, Exception):
                raise self._by_id_result
            if self._by_id_result is not None:
                return self._by_id_result
            return _symbols_list_res(
                [
                    {
                        "symbol_id": int(message.symbolId[0]),
                        "name": self._by_id_name,
                        "lot_size": self._by_id_lot_size,
                    }
                ]
            )
        raise AssertionError(f"fake client got unexpected message {name}")


def _demo_client(
    position_specs: list[dict], *, account: int = ACCT_A, **kw: Any
) -> RepairFakeClient:
    """Catalog WITHOUT the position's symbolId (lotSize omitted → dropped),
    mirroring the live demo wire shape from the card."""
    return RepairFakeClient(
        reconcile=_reconcile_res(position_specs),
        symbols_list=_symbols_list_res(
            [{"symbol_id": 3, "name": "EURUSD", "lot_size": 10_000_000}]
        ),
        **kw,
    )


class TestRepairSucceeds:
    def test_missing_lot_size_repaired_by_symbol_by_id(self, caplog):
        """Catalog entry lacks lotSize → single-id ProtoOASymbolByIdReq
        fills BOTH name and lotSize; no placeholder warning fires."""
        client = _demo_client(
            [{"position_id": "901", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}],
            by_id_name="USDJPY",
            by_id_lot_size=750_000,
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT_A)
        assert len(positions) == 1
        pos = positions[0]
        assert pos.symbol == "USDJPY"
        assert pos.volume_lots == Decimal("1")  # 750_000 / 750_000
        assert not any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        ), "repair success must NOT hit the loud placeholder path"
        # Card c85bf4e6: the batched catalog details fetch alone
        # resolves the id — no per-id repair send at all.
        assert client.symbol_by_id_sends == [USDJPY_SYMBOL_ID]

    def test_broken_catalog_fetch_still_repairs(self):
        """Even when the whole SymbolsList round-trip fails, the per-symbol
        repair path (then the loud catalog warning from f6f22701) still
        resolves the position's symbolId."""
        client = RepairFakeClient(
            reconcile=_reconcile_res(
                [{"position_id": "902", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}]
            ),
            symbols_list=SimpleNamespace(payloadType=2118),  # unusable: no .symbol
            by_id_name="USDJPY",
            by_id_lot_size=750_000,
        )
        positions = get_open_positions(client, ACCT_A)
        assert positions[0].symbol == "USDJPY"
        assert positions[0].volume_lots == Decimal("1")


class TestNameOnlyRepairSucceedsCardC85bf4e6:
    """Card c85bf4e6: a SymbolByIdRes that proves the NAME but carries
    lotSize=0 (the live demo shape for ids 1/2/4) is a SUCCESSFUL
    repair — (name, 0) — not exhaustion."""

    def test_name_only_repair_returns_name_and_zero_lot(self, caplog):
        client = _demo_client(
            [{"position_id": "951", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="USDJPY",
            by_id_lot_size=0,
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT_A)
        pos = positions[0]
        assert pos.symbol == "USDJPY", "real name, no SYMBOL_ placeholder"
        assert pos.volume_lots == Decimal("1")
        assert pos.volume_lots_proven is False
        assert not any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        ), "no placeholder warning on name-only repair"
        assert not any(
            "symbol repair: exhausted" in r.getMessage() for r in caplog.records
        ), "name-only proof must NOT exhaust the repair budget"
        # bcb6b232 lot-missing warning stays loud for the unproven lot.
        assert any(
            "name 'USDJPY' proven but lotSize missing" in r.getMessage()
            for r in caplog.records
        )
        # The supplemental catalog details fetch returns (name, 0) →
        # the catalog entry alone resolves the position; the per-id
        # repair closure is never invoked.
        assert client.symbol_by_id_sends == [USDJPY_SYMBOL_ID]


class TestAbsentIdSupplementalCatalogFetch:
    """Card c85bf4e6 fix 4: reconcile-position ids absent from the
    light-list catalog join the BATCHED details round-trip."""

    def test_absent_id_requested_in_catalog_details_fetch(self, caplog):
        # by_id carries a FULL entry (name + lot): the catalog fetch
        # alone must resolve id 4 — no repair round-trip at all.
        client = _demo_client(
            [{"position_id": "961", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}],
            by_id_name="USDJPY",
            by_id_lot_size=750_000,
        )
        with caplog.at_level(logging.INFO):
            positions = get_open_positions(client, ACCT_A)
        pos = positions[0]
        assert pos.symbol == "USDJPY"
        assert pos.volume_lots == Decimal("1")
        assert client.symbol_by_id_sends == [USDJPY_SYMBOL_ID], (
            "the single send must be the batched catalog details fetch, "
            "not the per-id repair"
        )
        assert not any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        )
        assert not any(
            "lotSize missing" in r.getMessage() for r in caplog.records
        ), "catalog entry carries the proven lot — no legacy-scale warning"


class TestCatalogInfoDiagnostic:
    """Card c85bf4e6 fix 5: one INFO line per successful catalog fetch."""

    def test_info_line_emitted_once_per_fetch(self, caplog):
        client = _demo_client(
            [{"position_id": "971", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}],
            by_id_name="USDJPY",
            by_id_lot_size=750_000,
        )
        with caplog.at_level(logging.INFO):
            get_open_positions(client, ACCT_A)
        info_lines = [
            r
            for r in caplog.records
            if r.levelno == logging.INFO
            and r.getMessage().startswith("symbol catalog: account=")
        ]
        assert len(info_lines) == 1, "exactly one INFO diagnostic per fetch"
        msg = info_lines[0].getMessage()
        assert f"account={ACCT_A}" in msg
        assert "entries=2" in msg, "EURUSD light entry + repaired USDJPY"
        assert "lot_unproven=0" in msg


class TestGenuinelyUnknownIdStillLoud:
    """Card c85bf4e6 regression guard: a NAMELESS id everywhere keeps
    the exhaustion + placeholder path loud and bounded."""

    def test_nameless_everywhere_exhausts_loud(self, caplog):
        client = _demo_client(
            [{"position_id": "981", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="",  # nameless everywhere → genuinely unknown
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT_A)
        assert positions[0].symbol == f"SYMBOL_{USDJPY_SYMBOL_ID}"
        assert any(
            "symbol repair: exhausted" in r.getMessage() for r in caplog.records
        )
        assert any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        )
        # Supplemental catalog send + MAX repair attempts.
        assert len(client.symbol_by_id_sends) == 1 + _SYMBOL_REPAIR_MAX_ATTEMPTS


class TestRepairExhaustedFallsThroughLoud:
    def test_repair_exhausted_loud_warning_placeholder(self, caplog):
        """Server proves NO name even on the details round-trip (the
        genuinely-unknown shape post-c85bf4e6; card c85bf4e6 made
        name-only proof a SUCCESS) → bounded retries exhaust → the
        EXISTING loud warning fires and legacy placeholder + /100_000
        scale apply — no new silent fallback."""
        client = _demo_client(
            [{"position_id": "903", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="",  # nameless everywhere → genuinely unknown
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT_A)
        pos = positions[0]
        assert pos.symbol == f"SYMBOL_{USDJPY_SYMBOL_ID}"
        assert pos.volume_lots == Decimal("1")
        assert pos.volume_lots_proven is False
        warnings = [
            r for r in caplog.records
            if "missing from symbol catalog" in r.message
        ]
        assert warnings, "fallback must stay LOUD"
        assert str(USDJPY_SYMBOL_ID) in warnings[0].getMessage()
        assert str(ACCT_A) in warnings[0].getMessage()
        # Bounded: supplemental catalog send + exactly
        # _SYMBOL_REPAIR_MAX_ATTEMPTS repair round-trips.
        assert (
            len(client.symbol_by_id_sends) == 1 + _SYMBOL_REPAIR_MAX_ATTEMPTS
        )
        assert any(
            "symbol repair: exhausted" in r.getMessage() for r in caplog.records
        )

    def test_wire_failure_during_repair_is_loud_and_bounded(self, caplog):
        client = _demo_client(
            [{"position_id": "904", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_result=RuntimeError("socket reset"),
        )
        caplog.set_level(logging.DEBUG)
        positions = get_open_positions(client, ACCT_A)
        assert positions[0].symbol == f"SYMBOL_{USDJPY_SYMBOL_ID}"
        # Card c85bf4e6: +1 supplemental catalog send (which also fails
        # → catalog None) before the MAX bounded repair attempts.
        assert (
            len(client.symbol_by_id_sends) == 1 + _SYMBOL_REPAIR_MAX_ATTEMPTS
        )
        assert any(
            "ProtoOASymbolByIdReq failed" in r.getMessage()
            for r in caplog.records
        ), "per-attempt wire failures must still be observable (DEBUG)"


class TestRepairCache:
    def test_cache_hit_repair_issued_once_for_repeated_symbol_id(self):
        """Two positions riding the SAME unresolved symbolId → exactly one
        SymbolById wire round-trip; the second is served from cache."""
        client = _demo_client(
            [
                {"position_id": "911", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000},
                {"position_id": "912", "symbol_id": USDJPY_SYMBOL_ID, "volume": 1_500_000},
            ],
            by_id_name="USDJPY",
            by_id_lot_size=750_000,
        )
        positions = get_open_positions(client, ACCT_A)
        assert len(positions) == 2
        assert client.symbol_by_id_sends == [USDJPY_SYMBOL_ID], (
            "one batched catalog details fetch resolves BOTH positions"
        )
        assert positions[0].symbol == "USDJPY"
        assert positions[1].volume_lots == Decimal("2")

    def test_cache_persists_across_queries_same_session(self):
        client = _demo_client(
            [{"position_id": "913", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}],
            by_id_name="USDJPY",
            by_id_lot_size=750_000,
        )
        get_open_positions(client, ACCT_A)
        get_open_positions(client, ACCT_A)
        # Each query does one batched catalog details fetch (which
        # resolves the id) — two sends total, no repair.
        assert client.symbol_by_id_sends == [USDJPY_SYMBOL_ID] * 2

    def test_per_account_cache_isolation(self):
        """Account A's cached repair must NOT serve account B — B issues
        its own round-trip and gets its own resolution."""
        client_a = _demo_client(
            [{"position_id": "921", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}],
            account=ACCT_A,
            by_id_name="USDJPY-A",
            by_id_lot_size=750_000,
        )
        client_b = _demo_client(
            [{"position_id": "922", "symbol_id": USDJPY_SYMBOL_ID, "volume": 500_000}],
            account=ACCT_B,
            by_id_name="USDJPY-B",
            by_id_lot_size=500_000,
        )
        pos_a = get_open_positions(client_a, ACCT_A)[0]
        pos_b = get_open_positions(client_b, ACCT_B)[0]
        assert client_a.symbol_by_id_sends == [USDJPY_SYMBOL_ID]
        assert client_b.symbol_by_id_sends == [USDJPY_SYMBOL_ID], (
            "account B must issue its own batched catalog details fetch — "
            "caches are per account"
        )
        assert pos_a.symbol == "USDJPY-A"
        assert pos_b.symbol == "USDJPY-B"


class TestSessionLifetimeBoundAcrossQueries:
    def test_exhaustion_negatively_cached_across_queries(self, caplog):
        """Review r1 MEDIUM-1 regression: a persistently-missing symbolId
        costs at most _SYMBOL_REPAIR_MAX_ATTEMPTS wire sends across the
        WHOLE session — the second get_open_positions query issues ZERO
        new SymbolById calls (negative cache), keeps the per-position
        fallback loud (f6f22701) but does NOT re-emit the exhaustion
        WARNING."""
        client = _demo_client(
            [{"position_id": "941", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="",  # nameless everywhere → repair exhausts (c85bf4e6)
        )
        with caplog.at_level(logging.WARNING):
            get_open_positions(client, ACCT_A)
        assert (
            len(client.symbol_by_id_sends) == 1 + _SYMBOL_REPAIR_MAX_ATTEMPTS
        ), "supplemental catalog fetch + MAX repair attempts"
        assert any(
            "symbol repair: exhausted" in r.getMessage() for r in caplog.records
        ), "first exhaustion must be LOUD"

        caplog.clear()
        get_open_positions(client, ACCT_A)  # second query, same session
        assert client.symbol_by_id_sends == [
            USDJPY_SYMBOL_ID
        ] * (2 + _SYMBOL_REPAIR_MAX_ATTEMPTS), (
            "per-session bound: second query issues only its supplemental "
            "catalog send — NO new repair attempts"
        )
        assert not any(
            "symbol repair: exhausted" in r.getMessage() for r in caplog.records
        ), "exhaustion WARNING is once-per-id-per-session (deduped)"
        fallback = [
            r for r in caplog.records
            if "missing from symbol catalog" in r.message
        ]
        assert fallback, "per-position fallback must stay LOUD every query"
        assert str(USDJPY_SYMBOL_ID) in fallback[0].getMessage()

    def test_exhaustion_cache_isolated_per_account(self):
        client_a = _demo_client(
            [{"position_id": "942", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            account=ACCT_A,
            by_id_name="",
        )
        client_b = _demo_client(
            [{"position_id": "943", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            account=ACCT_B,
            by_id_name="",
        )
        get_open_positions(client_a, ACCT_A)
        get_open_positions(client_b, ACCT_B)
        # B's exhaustion is independent of A's: B pays its own budget.
        assert (
            len(client_b.symbol_by_id_sends) == 1 + _SYMBOL_REPAIR_MAX_ATTEMPTS
        )


class TestParseSymbolIdMap:
    def test_valid_triple_parsed(self, caplog):
        from ctrader_broker.service import _parse_symbol_id_map

        with caplog.at_level(logging.INFO):
            mapping = _parse_symbol_id_map("4:USDJPY:100000")
        assert mapping == {4: ("USDJPY", 100_000)}
        assert any("symbol_id_map" in r.getMessage() for r in caplog.records)

    def test_multiple_valid_triples(self):
        from ctrader_broker.service import _parse_symbol_id_map

        mapping = _parse_symbol_id_map("4:USDJPY:100000, 7:XAUUSD:100")
        assert mapping == {4: ("USDJPY", 100_000), 7: ("XAUUSD", 100)}

    def test_malformed_entries_skipped_loud(self, caplog):
        from ctrader_broker.service import _parse_symbol_id_map

        with caplog.at_level(logging.WARNING):
            mapping = _parse_symbol_id_map(
                "oops, 4:USDJPY:notanumber, 4:USDJPY:0, 9::5, 4:USDJPY:100000"
            )
        # malformed / non-numeric / lot<=0 / empty-name triples skipped;
        # the valid triple survives.
        assert mapping == {4: ("USDJPY", 100_000)}
        skipped = [
            r for r in caplog.records if "skipped" in r.getMessage()
        ]
        assert len(skipped) >= 3, "every malformed triple must be loud"

    def test_empty_string_is_no_map(self):
        from ctrader_broker.service import _parse_symbol_id_map

        assert _parse_symbol_id_map("") is None
        assert _parse_symbol_id_map("   ") is None

    def test_unset_is_no_map(self):
        from ctrader_broker.service import _parse_symbol_id_map

        assert _parse_symbol_id_map(None) is None

    def test_all_entries_malformed_disables_hook(self, caplog):
        from ctrader_broker.service import _parse_symbol_id_map

        with caplog.at_level(logging.WARNING):
            mapping = _parse_symbol_id_map("bad triple here")
        assert mapping is None
        assert any("no usable triples" in r.getMessage() for r in caplog.records)


class TestBrokerConfigSymbolIdMap:
    """Card d193bdd0 — symbol_id_map is a BrokerConfig config key; the
    AYUMI_SYMBOL_ID_MAP env var is a documented FALLBACK only."""

    def test_from_env_parses_fallback(self):
        from ctrader_broker.config import SYMBOL_ID_MAP_ENV, BrokerConfig

        cfg = BrokerConfig.from_env(
            {SYMBOL_ID_MAP_ENV: "4:USDJPY:100000,7:XAUUSD:100"}
        )
        assert cfg.symbol_id_map == {4: ("USDJPY", 100_000), 7: ("XAUUSD", 100)}

    def test_from_env_unset_is_none(self):
        from ctrader_broker.config import BrokerConfig

        cfg = BrokerConfig.from_env({})
        assert cfg.symbol_id_map is None

    def test_from_env_malformed_fallback_is_none(self, caplog):
        from ctrader_broker.config import SYMBOL_ID_MAP_ENV, BrokerConfig

        with caplog.at_level(logging.WARNING):
            cfg = BrokerConfig.from_env({SYMBOL_ID_MAP_ENV: "bad triple"})
        assert cfg.symbol_id_map is None

    def test_explicit_config_field_preserved(self):
        """Direct construction keeps the field verbatim — config wins."""
        from ctrader_broker.config import BrokerConfig

        mapping = {4: ("USDJPY", 100_000)}
        cfg = BrokerConfig(symbol_id_map=mapping)
        assert cfg.symbol_id_map is mapping

    def test_service_alias_matches_config_parser(self):
        from ctrader_broker.config import parse_symbol_id_map
        from ctrader_broker.service import _parse_symbol_id_map

        assert _parse_symbol_id_map("4:USDJPY:100000") == parse_symbol_id_map(
            "4:USDJPY:100000"
        ) == {4: ("USDJPY", 100_000)}


class TestConfigSymbolIdMap:
    def test_map_used_only_after_retry_miss_and_loud_logged(self, caplog):
        """Demo server omits lotSize everywhere → repair exhausts → the
        OPTIONAL config symbol_id_map answers, loud-logged, and the
        placeholder path is avoided."""
        client = _demo_client(
            [{"position_id": "931", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="",  # nameless → genuine miss, map path (c85bf4e6)
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(
                client,
                ACCT_A,
                symbol_id_map={USDJPY_SYMBOL_ID: ("USDJPY", 100_000)},
            )
        pos = positions[0]
        assert pos.symbol == "USDJPY"
        assert pos.volume_lots == Decimal("1")
        assert any(
            "symbol_id_map override applied" in r.getMessage() for r in caplog.records
        ), "config-map use must be loud-logged"
        assert not any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        )

    def test_map_not_consulted_when_repair_succeeds(self, caplog):
        """Repair succeeds → config map never consulted, never logged."""
        client = _demo_client(
            [{"position_id": "932", "symbol_id": USDJPY_SYMBOL_ID, "volume": 750_000}],
            by_id_lot_size=750_000,
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(
                client,
                ACCT_A,
                symbol_id_map={USDJPY_SYMBOL_ID: ("WRONGNAME", 1)},
            )
        assert positions[0].symbol == "USDJPY"
        assert not any(
            "symbol_id_map override applied" in r.getMessage() for r in caplog.records
        )

    def test_map_absent_unchanged_behavior(self, caplog):
        """Default (map absent) = current behavior: repair exhausts →
        loud placeholder warning, no map logging."""
        client = _demo_client(
            [{"position_id": "933", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="",
        )
        with caplog.at_level(logging.WARNING):
            positions = get_open_positions(client, ACCT_A)
        assert positions[0].symbol == f"SYMBOL_{USDJPY_SYMBOL_ID}"
        assert any(
            "missing from symbol catalog" in r.getMessage() for r in caplog.records
        )
        assert not any(
            "symbol_id_map override applied" in r.getMessage() for r in caplog.records
        )

    def test_map_mismatched_id_ignored(self):
        """Map lacking this symbolId → loud placeholder fallback, exactly
        as if absent."""
        client = _demo_client(
            [{"position_id": "934", "symbol_id": USDJPY_SYMBOL_ID, "volume": 100_000}],
            by_id_name="",
        )
        positions = get_open_positions(
            client, ACCT_A, symbol_id_map={99: ("EURUSD", 100_000)}
        )
        assert positions[0].symbol == f"SYMBOL_{USDJPY_SYMBOL_ID}"
