"""T7 oracle rows of type ``derived``.

Expected values are read from recorded Kraken PUBLIC REST fixtures (fixtures/, recorded by
tools/record_public.py, sha256 pinned below and in fixtures/INDEX.toml). The connector's
parsed output must equal the raw fixture values.
"""

from __future__ import annotations

import asyncio
import importlib
from decimal import Decimal
from typing import Any

import pytest
from data_type_primitives.common import PriceType

from market_connector.hb_compat.event_bus import EventBus
from tests.acceptance.oracle.oracle_support import fixture, make_gateway, quote, replay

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
