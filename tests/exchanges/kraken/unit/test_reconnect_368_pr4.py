"""Kraken parity for #368 PR 4: reconnect resubscribe + gap_before through the real listen loop.

The public socket of a started ``KrakenGateway`` is failed (``ConnectionError``), so
``WsConnectorBase._supervise`` opens a NEW fake socket. Assertions are on the frames sent on the
new socket and on events decoded from raw JSON pushed into it. Kraken already implements this
(#370, ``_watch_reconnects``); these tests pin it end to end and are expected to be green.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from tests.exchanges.kraken.unit.stream_helpers import (
    PAIR,
    SNAP_ASKS,
    SNAP_BIDS,
    TRADE_FRAME,
    BookFeed,
)
from tests.exchanges.kraken.unit.test_private_ws_274 import (
    _CONNECT_TARGET,
    PrivWs,
    Rig,
    TokenRest,
    until,
)
from tests.unit.transport import test_ws_base as wsb

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from market_connector.primitives import OrderBookUpdate, TradeEvent

WAIT = 1.5  # Kraken's reconnect watcher polls the connection generation every 0.1s


class DropWs(wsb._FakeWs):
    def drop(self) -> None:
        self._queue.put_nowait("__drop__")

    async def __anext__(self) -> str:
        frame = await self._queue.get()
        if frame == "__drop__":
            raise ConnectionError("connection dropped")
        return frame

    def subscribed(self, name: str) -> list[dict[str, Any]]:
        frames = [json.loads(raw) for raw in self.sent]
        return [
            f for f in frames if f.get("event") == "subscribe" and f["subscription"]["name"] == name
        ]


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Rig, list[DropWs]]]:
    gw = KrakenGateway(api_key="k", secret_key="c2VjcmV0")
    gw._rest = TokenRest()
    pubs: list[DropWs] = []
    the_rig = Rig(gw=gw, rest=gw._rest, pub=wsb._FakeWs())  # pub unused: sockets are in `pubs`

    async def _connect(url: str, *_: Any, **__: Any) -> Any:
        if "ws-auth" in url:
            sock = PrivWs(the_rig)
            the_rig.privs.append(sock)
            return sock
        pub = DropWs()
        pubs.append(pub)
        return pub

    monkeypatch.setattr(_CONNECT_TARGET, _connect)
    gw._ws._reconnect_delay = 0.01
    await gw.start()
    try:
        yield the_rig, pubs
    finally:
        await gw.stop()


async def test_book_and_trade_resubscribe_and_book_gap_through_the_listen_loop(
    rig: tuple[Rig, list[DropWs]],
) -> None:
    the_rig, pubs = rig
    feed = BookFeed()
    book: list[OrderBookUpdate] = []
    trades: list[TradeEvent] = []
    async with (
        await the_rig.gw.subscribe_orderbook(PAIR, book.append, depth=25),
        await the_rig.gw.subscribe_trades(PAIR, trades.append),
    ):
        pubs[0].push(feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        await until(lambda: len(book) >= 1, WAIT)
        assert book[0].gap_before is False

        pubs[0].drop()
        await until(
            lambda: len(pubs) >= 2 and pubs[1].subscribed("book") and pubs[1].subscribed("trade"),
            WAIT,
        )
        new = pubs[1]
        assert new.subscribed("book")[0]["pair"] == [PAIR]
        assert new.subscribed("trade")[0]["pair"] == [PAIR]

        new.push(feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        new.push(feed.update(asks=[["5541.30000", "3.00000000", "1534614300.000000"]]))
        new.push(TRADE_FRAME)
        await until(lambda: len(book) >= 3 and len(trades) >= 2, WAIT)

    assert book[1].is_snapshot is True
    assert book[1].gap_before is True
    assert book[2].is_snapshot is False
    assert book[2].gap_before is False


async def test_exited_subscription_is_not_resubscribed(
    rig: tuple[Rig, list[DropWs]],
) -> None:
    the_rig, pubs = rig
    async with await the_rig.gw.subscribe_orderbook(PAIR, lambda _: None, depth=25):
        async with await the_rig.gw.subscribe_trades(PAIR, lambda _: None):
            pass
        pubs[0].drop()
        await until(lambda: len(pubs) >= 2 and pubs[1].subscribed("book"), WAIT)
        assert pubs[1].subscribed("trade") == []
