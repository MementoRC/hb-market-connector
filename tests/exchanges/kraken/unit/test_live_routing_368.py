"""Kraken public streams through the REAL decode + route path (#368), RED step.

Raw Kraken v1 JSON text frames are pushed into the fake public socket of a real, started
``KrakenGateway``. They travel through the live ``WsConnectorBase._listen_loop``:
``json.loads`` -> ``KRAKEN_WS_DECODER.decode`` -> ``_route_message`` -> routing table -> handler.
Only the socket is faked. This catches handlers that expect the full array frame while the
decoder (``PositionalArrayDecoder(payload_index=1)``) routes them ``raw[1]``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from tests.exchanges.kraken.unit.stream_helpers import (
    PAIR,
    SNAP_ASKS,
    SNAP_BIDS,
    TRADE_FRAME,
    BookFeed,
)
from tests.exchanges.kraken.unit.test_private_ws_274 import Rig, open_rig, until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from market_connector.primitives import OrderBookUpdate, TradeEvent

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "ws"


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    async with open_rig(monkeypatch) as opened:
        yield opened


def push_text(rig: Rig, frame: Any) -> None:
    """Deliver *frame* as a raw JSON text message on the public socket."""
    rig.pub._queue.put_nowait(json.dumps(frame))


def _fixture(name: str) -> Any:
    return json.loads((_FIXTURES / name).read_text())


def _levels(updates: list[OrderBookUpdate], side: str) -> set[Decimal]:
    return {price for u in updates for price, _ in getattr(u, side)}


# ---------------------------------------------------------------------------
# (a) subscribe_orderbook
# ---------------------------------------------------------------------------


async def test_orderbook_snapshot_frame_yields_one_snapshot_update(rig: Rig) -> None:
    received: list[OrderBookUpdate] = []
    async with await rig.gw.subscribe_orderbook(PAIR, received.append, depth=25):
        push_text(rig, BookFeed().snapshot(SNAP_ASKS, SNAP_BIDS))
        await until(lambda: len(received) >= 1)

    assert len(received) == 1
    assert received[0].is_snapshot is True
    assert len(received[0].asks) == len(SNAP_ASKS)
    assert len(received[0].bids) == len(SNAP_BIDS)


async def test_orderbook_one_side_update_frame_yields_that_side(rig: Rig) -> None:
    feed = BookFeed()
    received: list[OrderBookUpdate] = []
    async with await rig.gw.subscribe_orderbook(PAIR, received.append, depth=25):
        push_text(rig, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        await until(lambda: len(received) >= 1)
        push_text(rig, feed.update(asks=[["5541.30000", "3.00000000", "1534614300.000000"]]))
        await until(lambda: len(received) >= 2)

    assert received[1].is_snapshot is False
    assert Decimal("5541.30000") in _levels(received[1:], "asks")


async def test_orderbook_both_sides_update_frame_yields_both_sides(rig: Rig) -> None:
    feed = BookFeed()
    received: list[OrderBookUpdate] = []
    async with await rig.gw.subscribe_orderbook(PAIR, received.append, depth=25):
        push_text(rig, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        await until(lambda: len(received) >= 1)
        push_text(
            rig,
            feed.update(
                asks=[["5541.30000", "3.00000000", "1534614300.000000"]],
                bids=[["5541.20000", "2.00000000", "1534614300.000001"]],
            ),
        )
        await until(lambda: len(received) >= 2)

    updates = received[1:]
    assert Decimal("5541.30000") in _levels(updates, "asks")
    assert Decimal("5541.20000") in _levels(updates, "bids")


# ---------------------------------------------------------------------------
# (b) subscribe_trades
# ---------------------------------------------------------------------------


async def test_trades_frame_yields_one_trade_event_per_trade(rig: Rig) -> None:
    received: list[TradeEvent] = []
    async with await rig.gw.subscribe_trades(PAIR, received.append):
        push_text(rig, TRADE_FRAME)
        await until(lambda: len(received) >= 2)

    assert len(received) == len(TRADE_FRAME[1])
    assert [t.price for t in received] == [Decimal("5541.20000"), Decimal("6060.00000")]


# ---------------------------------------------------------------------------
# (c) raw variants
# ---------------------------------------------------------------------------


async def test_orderbook_raw_delivers_snapshot_via_live_path(rig: Rig) -> None:
    received: list[Any] = []
    async with await rig.gw.subscribe_orderbook_raw(PAIR, received.append, depth=25):
        push_text(rig, _fixture("book_snapshot.json"))
        await until(lambda: len(received) >= 1)

    assert len(received) == 1


async def test_trades_raw_delivers_event_via_live_path(rig: Rig) -> None:
    received: list[Any] = []
    async with await rig.gw.subscribe_trades_raw(PAIR, received.append):
        push_text(rig, TRADE_FRAME)
        await until(lambda: len(received) >= 1)

    assert len(received) == 1
    assert len(received[0].trades) == len(TRADE_FRAME[1])


# ---------------------------------------------------------------------------
# (d) regression: private channels already receive the full frame
# ---------------------------------------------------------------------------


async def test_private_own_trades_still_routed_via_live_path(rig: Rig) -> None:
    received: list[Any] = []
    async with await rig.gw.subscribe_own_trades(received.append):
        rig.priv.push(_fixture("own_trades.json"))
        await until(lambda: len(received) >= 1)

    assert len(received) == 1
