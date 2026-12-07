"""T7 oracle rows of type ``derived``.

Expected values are read from recorded Kraken PUBLIC REST fixtures (fixtures/, recorded by
tools/record_public.py, sha256 pinned below and in fixtures/INDEX.toml). The connector's
parsed output must equal the raw fixture values.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
from decimal import Decimal
from typing import Any

import pytest
from data_type_primitives.common import PriceType

from market_connector.hb_compat.event_bus import EventBus
from tests.acceptance.oracle.oracle_support import (
    fixture,
    fixture_step,
    fixture_steps,
    make_gateway,
    private_fixture,
    quote,
    replay,
)

pytestmark = pytest.mark.oracle

CORE_MOD = "market_connector.exchanges.kraken.hb_compat.kraken_connector_core"
ASSETPAIRS = (
    "kraken-assetpairs-XBTUSDETHUSD",
    "d8cda3a2d1c00acc8647e07501df7fd5a946870c0b792ae3666e53541421cdec",
)
DEPTH = (
    "kraken-depth-XBTUSD-10",
    "0695661e2d78c37fe86d98ecfd2820243c245c36163b4439b16dfc9007987b85",
)
TICKER = (
    "kraken-ticker-XBTUSD",
    "db91d0ff319dc6d14ec043455fc5dc44479775562e4c72d659895f5a8c6f02ae",
)


def _core(replies: dict[str, dict[str, Any]]) -> Any:
    gateway = make_gateway(replay(replies))
    cls = importlib.import_module(CORE_MOD).KrakenConnectorCore
    return cls(gateway, event_bus=EventBus(name="oracle-derived"))


def _hb_pair(core: Any, altname: str) -> str:
    return next(pair for pair, wire in core._wire_pairs.items() if wire == altname)


def test_d1_asset_pairs_fixture_to_trading_rules() -> None:
    """D1 | derived | fixture kraken-assetpairs-XBTUSDETHUSD sha256 d8cda3a2d1c0...1421cdec.

    Parsed trading rules equal the raw AssetPairs values: ordermin, costmin, tick_size
    (price increment) and lot_decimals (size increment). Quotes: Q-KRK-PAIR-ORDERMIN-001,
    Q-KRK-PAIR-COSTMIN-001, Q-KRK-PAIR-TICKSIZE-001, Q-KRK-PAIR-LOTDEC-001.
    """
    for qid in (
        "Q-KRK-PAIR-ORDERMIN-001",
        "Q-KRK-PAIR-COSTMIN-001",
        "Q-KRK-PAIR-TICKSIZE-001",
        "Q-KRK-PAIR-LOTDEC-001",
    ):
        quote(qid)
    raw = fixture(*ASSETPAIRS)
    core = _core({"asset_pairs": raw})
    asyncio.run(core.update_trading_rules())
    assert len(raw["result"]) == 2
    for info in raw["result"].values():
        rule = core.trading_rules[_hb_pair(core, info["altname"])]
        assert rule.min_order_size == Decimal(info["ordermin"]), info["altname"]
        assert rule.min_notional_size == Decimal(info["costmin"]), info["altname"]
        assert rule.min_price_increment == Decimal(info["tick_size"]), info["altname"]
        assert rule.min_base_amount_increment == Decimal(1).scaleb(-info["lot_decimals"])


def _levels(raw_levels: list[list[Any]]) -> list[tuple[Decimal, Decimal]]:
    return [(Decimal(price), Decimal(size)) for price, size, *_ in raw_levels]


def test_d2_depth_fixture_to_order_book_snapshot() -> None:
    """D2 | derived | fixture kraken-depth-XBTUSD-10 sha256 0695661e2d78...07987b85.

    The REST snapshot carries exactly the fixture's levels (price and size, in fixture
    order), and the core's cached book holds the same levels best-first.
    """
    raw = fixture(*DEPTH)
    (book,) = raw["result"].values()
    gateway = make_gateway(replay({"depth": raw}))
    snapshot = asyncio.run(gateway.get_orderbook("XBTUSD", 10))
    assert snapshot.bids == _levels(book["bids"])
    assert snapshot.asks == _levels(book["asks"])
    assert len(snapshot.bids) == len(snapshot.asks) == 10

    core = _core({"asset_pairs": fixture(*ASSETPAIRS), "depth": raw})
    asyncio.run(core.update_trading_rules())
    hb_pair = _hb_pair(core, "XBTUSD")
    asyncio.run(core.update_order_book(hb_pair))
    cached = core.get_order_book(hb_pair)
    assert [(e.price, e.quantity) for e in cached.bids] == sorted(
        _levels(book["bids"]), reverse=True
    )
    assert [(e.price, e.quantity) for e in cached.asks] == sorted(_levels(book["asks"]))


def test_d3_ticker_fixture_to_prices() -> None:
    """D3 | derived | fixture kraken-ticker-XBTUSD sha256 db91d0ff319d...6f02ae.

    Quotes Q-KRK-TICKER-001..003. The gateway ticker's ask (a), bid (b) and last-trade (c)
    arrays have the documented arity and, parsed as Decimal, the fixture's values; the
    core's price cache holds best bid = b[0], best ask = a[0], last trade = c[0] and the
    mid price (b[0] + a[0]) / 2.
    """
    import re

    raw = fixture(*TICKER)
    (tick,) = raw["result"].values()
    gateway = make_gateway(replay({"ticker": raw}))
    parsed = asyncio.run(gateway.get_ticker("XBTUSD"))
    # Schema (Q-KRK-TICKER-001..003): a and b are [price, whole lot volume, lot volume],
    # c is [price, lot volume]; the arity comes from the quoted placeholders.
    for key, qid in (
        ("a", "Q-KRK-TICKER-001"),
        ("b", "Q-KRK-TICKER-002"),
        ("c", "Q-KRK-TICKER-003"),
    ):
        arity = len(re.findall(r"<[^>]+>", quote(qid)))
        assert len(parsed[key]) == len(tick[key]) == arity, f"{key}: arity"
        assert [Decimal(v) for v in parsed[key]] == [Decimal(v) for v in tick[key]], key

    core = _core({"asset_pairs": fixture(*ASSETPAIRS), "ticker": raw})
    asyncio.run(core.update_trading_rules())
    hb_pair = _hb_pair(core, "XBTUSD")
    asyncio.run(core.update_prices([hb_pair]))
    bid, ask, last = Decimal(tick["b"][0]), Decimal(tick["a"][0]), Decimal(tick["c"][0])
    assert core.get_price_by_type(hb_pair, PriceType.BestBid) == bid
    assert core.get_price_by_type(hb_pair, PriceType.BestAsk) == ask
    assert core.get_price_by_type(hb_pair, PriceType.LastTrade) == last
    assert core.get_price_by_type(hb_pair, PriceType.MidPrice) == (bid + ask) / 2


# Owner-recorded live private fixture (tools/record_private.py TOOL_VERSION 3, 2026-12-05).
# txids are TXID-n placeholders (relations kept). The file is hashed in MANIFEST.sha256 too.
C001_C002 = (
    "kraken-private-c001-c002-2026-12-05",
    "e5c5bd2037cc15d0e44de8666793f75d8a01f01443dfebbd074ddfe30b5843d6",
)
C001_C002_PATH = "fixtures/private/kraken_c001_c002_2026-12-05.json"


def test_d4_released_close_refid_is_entry_txid() -> None:
    """D4 | derived | fixture kraken_c001_c002_2026-12-05 sha256 e5c5bd20...5843d6 | OD-006.

    Acknowledged (owner, 2026-12-06): the fixture was emitted by record_private.py v3 at
    commit 6b7529dd (tool_sha256 6453c378...; hash VERIFIED from git history on 2026-12-06);
    see README "Private fixtures".

    Source paths in fixtures/private/kraken_c001_c002_2026-12-05.json:
    ``steps[a_entry_add_order].response.result.txid[0]`` ("TXID-1", the entry),
    ``steps[a_poll_open_orders].response.result.open["TXID-2"].refid`` (the released close,
    "TXID-1") and ``findings.C-001_released_close_refid_equals_entry_txid``.
    The released close is tracked by its ``refid`` = the entry txid (OD-006). Fixture level:
    the close's refid equals the entry txid and the close has no ``descr.close``. Connector
    level: the recorded open-orders reply (userref replaced by a valid link userref) is
    listed as ONE leg of group "5" (the group of the input, as is the control's) whose venue
    order id is the close txid and whose link tag is "-82". The relation is decided by
    OD-006 (owner, 2026-12-06): a refid-linked released close is leg 1 of its entry's group,
    the entry being leg 0. The numeric tags use the codec's DOCUMENTED layout (class
    docstring, linked_order_codec.py:107: userref = -(1 + ((group << 4) | leg))) computed
    with plain arithmetic in the test: entry (5, 0) = -81, close (5, 1) = -82. The codec is
    not called (neither encode nor decode). The same reply with ``refid`` removed (no entry
    listed, no other closer) keeps the order's own userref (-81) as its tag.
    The poll evidence is searched over all ``a_poll_open_orders`` steps (``_2``, ``_3``...).

    Acknowledgement (audit item (b), OD-006, 2026-12-07): the tags ``-81`` / ``-82`` and the
    group-5 layout are MIRRORED from the codec's own class docstring; there is no external
    source (Kraken documents ``userref`` only as an int32, not any link layout). They are
    therefore a documented-layout expectation, not an independent oracle. What IS independent
    is the leg relation (a refid-linked released close is leg 1, the entry leg 0): OD-006.
    """
    raw = private_fixture(*C001_C002)
    assert raw["findings"]["C-001_released_close_refid_equals_entry_txid"] is True
    (entry_txid,) = fixture_step(raw, "a_entry_add_order")["response"]["result"]["txid"]
    # Search ALL poll steps (the recorder suffixes repeats _2, _3); take the order whose
    # refid is the entry txid, together with the poll reply that listed it.
    matches = [
        (step["response"], txid, order)
        for step in fixture_steps(raw, "a_poll_open_orders")
        for txid, order in step["response"]["result"]["open"].items()
        if order.get("refid") == entry_txid
    ]
    assert matches, "no polled open order has refid == entry txid"
    reply, close_txid, close = matches[0]
    reply = {**reply, "result": {"open": {close_txid: close}}}
    assert close["refid"] == entry_txid
    assert close_txid != entry_txid
    assert close["descr"]["close"] == ""

    # Plain arithmetic, no codec call. Documented userref layout (class docstring of
    # KrakenUserrefLinkCodec, linked_order_codec.py:107): userref = -(1 + ((group << 4) | leg)).
    # Decided relation (OD-006, owner 2026-12-06): a refid-linked released close is leg 1 of
    # its entry's group; the entry is leg 0. Group 5: entry (leg 0) = -(1 + 80) = -81,
    # released close (leg 1) = -(1 + 81) = -82.
    entry_userref = -(1 + ((5 << 4) | 0))
    close_userref = -(1 + ((5 << 4) | 1))
    # Mirrored from the codec docstring (no external source, see the docstring note); the leg
    # relation behind it is OD-006.
    assert (entry_userref, close_userref) == (-81, -82)

    def _legs(refid: str | None) -> list[Any]:
        data = copy.deepcopy(reply)
        order = data["result"]["open"][close_txid]
        order["userref"] = entry_userref
        if refid is None:
            del order["refid"]
        gateway = make_gateway(replay({"open_orders": data}))
        return list(asyncio.run(gateway.list_open_legs("XBTUSD")))

    (control,) = _legs(None)  # no refid: an untouched order keeps its own userref as tag
    assert control.link_tag == str(entry_userref)
    (leg,) = _legs(entry_txid)  # OD-006: refid = the entry txid marks it a released close
    assert leg.venue_order_id == close_txid
    # Concrete expectations from the decided relation and the documented layout: the input
    # is group 5 leg 0 (-81); the refid-linked close is leg 1 of group 5, tag "-82". Both
    # group ids must be present (not None) and be group 5.
    assert control.group_id == "5"
    assert leg.group_id == "5"
    # "-82" is the codec's documented layout, not an external fact (OD-006 backs the leg relation).
    assert leg.link_tag == str(close_userref) == "-82"
    assert leg.link_tag != control.link_tag


def test_d5_negative_userref_echoed_as_int_and_inherited() -> None:
    """D5 | derived | fixture kraken_c001_c002_2026-12-05 sha256 e5c5bd20...5843d6 | OD-007.

    Acknowledged (owner, 2026-12-06): the fixture was emitted by record_private.py v3 at
    commit 6b7529dd (tool_sha256 6453c378...; hash VERIFIED from git history on 2026-12-06);
    see README "Private fixtures".

    Source paths: ``provenance.userref`` (-17), ``steps[a_entry_add_order].request.userref``
    ("-17"), ``steps[a_entry_query_orders].response.result["TXID-1"].userref`` (-17, int),
    ``steps[a_poll_open_orders].response.result.open["TXID-2"].userref`` (-17, int) and
    ``findings.C-002_negative_userref_echoed_in_open_orders`` /
    ``findings.C-001_released_close_inherits_userref``. A negative userref is accepted and
    echoed as the int -17 on the entry and on the released close (it inherits the userref).
    The connector's order parser keeps it as the int -17 (not abs, not str) for both orders.
    Caveat (OD-007): negative userrefs are undocumented by Kraken, observed live 2026-12-05.
    """
    from market_connector.exchanges.kraken.schemas.rest import OrderInfo

    raw = private_fixture(*C001_C002)
    assert raw["findings"]["C-002_negative_userref_echoed_in_open_orders"] is True
    assert raw["findings"]["C-001_released_close_inherits_userref"] is True
    assert raw["findings"]["entry_userref_echoed_in_query_orders"] is True
    assert raw["provenance"]["userref"] == -17
    assert fixture_step(raw, "a_entry_add_order")["request"]["userref"] == "-17"
    # Txids come from the fixture itself: the entry from AddOrder, the released close as the
    # polled order whose refid is the entry txid. ALL query and poll steps are searched.
    (entry_txid,) = fixture_step(raw, "a_entry_add_order")["response"]["result"]["txid"]
    entries = [
        step["response"]["result"][entry_txid]
        for step in fixture_steps(raw, "a_entry_query_orders")
        if entry_txid in step["response"]["result"]
    ]
    assert entries, "entry not found in any QueryOrders step"
    closes = [
        order
        for step in fixture_steps(raw, "a_poll_open_orders")
        for order in step["response"]["result"]["open"].values()
        if order.get("refid") == entry_txid
    ]
    assert closes, "released close not found in any poll step"
    entry, close = entries[0], closes[0]
    assert all(o["userref"] == -17 for o in (*entries, *closes)), "userref differs between steps"
    for name, order in (("entry", entry), ("close", close)):
        assert type(order["userref"]) is int, name
        assert order["userref"] == -17, name
        parsed = OrderInfo.model_validate(order)
        assert type(parsed.userref) is int, name
        assert parsed.userref == -17, name


def test_d6_userref_and_cl_ord_id_mutually_exclusive_live() -> None:
    """D6 | derived | fixture kraken_c001_c002_2026-12-05 sha256 e5c5bd20...5843d6 | OD-007.

    Acknowledged (owner, 2026-12-06): the fixture was emitted by record_private.py v3 at
    commit 6b7529dd (tool_sha256 6453c378...; hash VERIFIED from git history on 2026-12-06);
    see README "Private fixtures".

    Source paths: ``steps[probe_add_order].request`` (carries both ``userref`` and
    ``cl_ord_id``, ``validate`` true), ``steps[probe_add_order].response.error[0]``
    ("EGeneral:Invalid arguments:request cannot contain both userref and cl_ord_id"),
    ``findings.userref_and_cl_ord_id_mutually_exclusive``. Kraken rejects an AddOrder with
    both; the connector rejects the same combination locally with ValueError and sends nothing.
    """
    raw = private_fixture(*C001_C002)
    probe = fixture_step(raw, "probe_add_order")
    assert raw["findings"]["userref_and_cl_ord_id_mutually_exclusive"] is True
    assert {"userref", "cl_ord_id"} <= set(probe["request"])
    assert probe["request"]["validate"] == "true", "the probe must be validate-only"
    assert probe["response"]["error"] == [
        "EGeneral:Invalid arguments:request cannot contain both userref and cl_ord_id"
    ]
    assert probe["response"]["result"]["txid"] == []

    rest = replay({"add_order": {"error": [], "result": {"descr": {"order": "x"}, "txid": ["T"]}}})
    gateway = make_gateway(rest)
    with pytest.raises(ValueError):
        asyncio.run(
            gateway.place_order(
                "XBTUSD", "limit", "buy", Decimal("1"), Decimal("1"), userref=-17, cl_ord_id="abc"
            )
        )
    assert rest.bodies("add_order") == []


def test_d7_cl_ord_id_rejected_with_conditional_close() -> None:
    """D7 | derived | fixture kraken_c001_c002_2026-12-05 sha256 e5c5bd20...5843d6 | OD-006.

    Acknowledged (owner, 2026-12-06): (1) the fixture was emitted by record_private.py v3 at
    commit 6b7529dd (tool_sha256 6453c378...; hash VERIFIED from git history on 2026-12-06);
    see README "Private fixtures". (2) Scope: the
    connector's place_order has no conditional-close parameter, so the connector half only
    pins that a cl_ord_id body carries no close[...] key; the live fixture half carries the
    claim (OD-006).

    Source paths: ``steps[b_entry_add_order].request`` (``cl_ord_id`` plus
    ``close[ordertype]`` / ``close[price]``), ``steps[b_entry_add_order].response.error[0]``
    ("EOrder:cl_ord_id is not supported on conditional close"),
    ``findings.cl_ord_id_rejected_on_conditional_close``; cycle B findings are null (no
    released close was recorded under cl_ord_id). So a conditional close can be identified
    only by ``refid`` / ``userref`` (D4, D5), never by ``cl_ord_id``. The connector's AddOrder
    body for a ``cl_ord_id`` order carries no ``close[...]`` field, so it cannot produce the
    rejected combination.
    """
    raw = private_fixture(*C001_C002)
    step = fixture_step(raw, "b_entry_add_order")
    assert raw["findings"]["cl_ord_id_rejected_on_conditional_close"] is True
    assert "cl_ord_id" in step["request"]
    close_keys = {key: value for key, value in step["request"].items() if key.startswith("close")}
    assert set(close_keys) == {"close[ordertype]", "close[price]"}
    assert close_keys["close[ordertype]"] == "limit"
    assert Decimal(close_keys["close[price]"]) > 0
    assert step["response"]["error"] == ["EOrder:cl_ord_id is not supported on conditional close"]
    assert step["response"]["result"]["txid"] == []
    assert raw["findings"]["C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid"] is None

    rest = replay({"add_order": {"error": [], "result": {"descr": {"order": "x"}, "txid": ["T"]}}})
    gateway = make_gateway(rest)
    asyncio.run(
        gateway.place_order("XBTUSD", "limit", "buy", Decimal("1"), Decimal("1"), cl_ord_id="abc-1")
    )
    (body,) = rest.bodies("add_order")
    assert body["cl_ord_id"] == "abc-1"
    assert not any(str(key).startswith("close") for key in body)
