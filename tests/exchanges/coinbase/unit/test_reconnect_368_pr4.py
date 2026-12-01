"""Acceptance tests (#368, PR 4): Coinbase market streams survive a reconnect.

RED step. Every reconnect here is REAL: a faked socket of a started ``CoinbaseGateway`` is made
to fail (``ConnectionError`` from its async iterator), ``WsConnectorBase._supervise`` notices the
drop and opens a NEW faked socket through the patched ``websockets.connect``. Assertions are on the
frames sent on the new socket and on events decoded from raw JSON pushed into it; no internal
resubscribe method is called.

Pinned decisions:

* Resubscribe: after a reconnect, every ``subscribe_*`` context still open re-sends its wire
  subscribe frame ``{"type": "subscribe", "product_ids": [pair], "channel": "level2" |
  "market_trades"}`` on the new socket, with no frame needed from the venue and no help from the
  caller. Contexts that already exited are not resubscribed. A reconnect that itself fails and is
  retried still ends with the replay on the socket that finally opens.
* Gap: the first book update emitted after a reconnect carries ``gap_before=True`` whether it is
  the resync snapshot (also ``is_snapshot=True``) or a bare update. The next contiguous update is
  False. This repeats on every reconnect. A subscription entered AFTER the reconnect has no gap.
* Rejection: the venue answers a bad subscribe with an ``{"type": "error", ...}`` frame. Entering
  the context then raises ``SubscriptionRejectedError`` (message names the product), the route is
  dropped, and the rejected subscription is never replayed after a later reconnect. Accepted
  subscribes (answered by a ``subscriptions`` ack envelope) work as before.

The issue (#368 PR 4) says only "resubscribe, then a resync snapshot with gap_before=True"; the
rejection contract comes from the deferred PR #371 review thread and is pinned here.
"""
# ruff: noqa: F811  (the imported fixtures are re-requested by name as test arguments)

from __future__ import annotations

import asyncio
import itertools
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from market_connector.exceptions import SubscriptionRejectedError
from market_connector.exchanges.coinbase.coinbase_gateway import CoinbaseGateway
from market_connector.exchanges.coinbase.config import CoinbaseConfig
from market_connector.transport.response import Response
from tests.exchanges.coinbase.unit.test_stream_conformance_368 import (  # noqa: F401
    _CONNECT_TARGET,
    FIXED_NS,
    OTHER,
    PAIR,
    SNAP,
    FakeWs,
    Rig,
    envelope,
    l2,
    private_pem,
    trade,
    trades_frame,
    until,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from market_connector.primitives import OrderBookUpdate, TradeEvent

BAD = "BAD-PAIR"
WAIT = 1.0
_DROP = "__drop__"


class DropWs(FakeWs):
    """Fake market socket that can fail on demand and can answer subscribe frames."""

    def __init__(self, url: str, responder: Callable[..., Any] | None) -> None:
        super().__init__(url)
        self._responder = responder

    def drop(self) -> None:
        self._queue.put_nowait(_DROP)

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item == _DROP:
            raise ConnectionError("connection dropped")
        return item

    async def send(self, data: str) -> None:
        await super().send(data)
        reply = self._responder(json.loads(data)) if self._responder else None
        if reply is not None:
            self.push_text(reply)

    def wire(self) -> set[tuple[str, str]]:
        """``(wire channel, product)`` of every subscribe frame sent on this socket."""
        return {
            (f["channel"], p)
            for f in map(json.loads, self.sent)
            if f.get("type") == "subscribe"
            for p in f["product_ids"]
        }

    def types(self) -> set[str]:
        return {json.loads(s).get("type") for s in self.sent}


class ReconnectRig(Rig):
    """``Rig`` whose market socket is replaceable: ``market`` is always the newest socket."""

    def __init__(self, gateway: CoinbaseGateway) -> None:
        super().__init__(gateway)
        self.responder: Callable[..., Any] | None = None
        self.fail_next_connects = 0

    def connect(self, url: str, *_: Any, **__: Any) -> DropWs:
        if self.fail_next_connects > 0:
            self.fail_next_connects -= 1
            raise ConnectionError("connection refused")
        # Read ``self.responder`` at send time: tests install it after the socket is open.
        ws = DropWs(url, lambda frame: self.responder(frame) if self.responder else None)
        self.sockets[url].append(ws)
        return ws

    @property
    def all_markets(self) -> list[DropWs]:
        return self.sockets[self.gw._config.ws_url]  # type: ignore[return-value]

    @property
    def market(self) -> DropWs:  # type: ignore[override]
        return self.all_markets[-1]

    def drop(self) -> None:
        self.market.drop()

    async def reconnected(self, generation: int, expect: set[tuple[str, str]]) -> None:
        """Wait for socket number *generation* to be open with at least *expect* subscribed."""
        await until(
            lambda: len(self.all_markets) >= generation and expect <= self.market.wire(),
            WAIT,
        )


@pytest.fixture
async def rrig(private_pem: str) -> AsyncIterator[ReconnectRig]:
    gateway = CoinbaseGateway(
        CoinbaseConfig(api_key="organizations/org-1/apiKeys/key-1", secret_key=private_pem)
    )
    gateway._now_ns = lambda: FIXED_NS  # type: ignore[attr-defined]
    the_rig = ReconnectRig(gateway)
    gateway._ws._reconnect_delay = 0.01  # real backoff, just short
    gateway._ws._max_reconnect_delay = 0.05
    with (
        patch.object(gateway._rest, "request", new=AsyncMock(return_value=Response(raw={}))),
        patch.object(gateway._rest, "close", new=AsyncMock()),
        patch(_CONNECT_TARGET, AsyncMock(side_effect=the_rig.connect)),
    ):
        await gateway.start()
        try:
            yield the_rig
        finally:
            await gateway.stop()


def _responder() -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """Venue stand-in: error for ``BAD-PAIR`` subscribes, a ``subscriptions`` ack otherwise."""
    seq = itertools.count(1)

    def reply(frame: dict[str, Any]) -> dict[str, Any] | None:
        if frame.get("type") != "subscribe":
            return None
        if BAD in frame["product_ids"]:
            return {
                "type": "error",
                "message": "failed to subscribe",
                "reason": f"invalid product_id: {BAD}",
            }
        ack = {"subscriptions": {frame["channel"]: frame["product_ids"]}}
        return envelope(next(seq), "subscriptions", [ack])

    return reply


BOOK_PAIR = ("level2", PAIR)
BOOK_OTHER = ("level2", OTHER)
TRADES_PAIR = ("market_trades", PAIR)


# ---------------------------------------------------------------------------
# A. Resubscribe on the new socket
# ---------------------------------------------------------------------------


class TestResubscribe:
    async def test_every_active_subscription_resends_its_subscribe_frame(
        self, rrig: ReconnectRig
    ) -> None:
        async with (
            await rrig.gw.subscribe_orderbook(PAIR, lambda _: None),
            await rrig.gw.subscribe_orderbook(OTHER, lambda _: None),
            await rrig.gw.subscribe_trades(PAIR, lambda _: None),
        ):
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR, BOOK_OTHER, TRADES_PAIR})
            assert rrig.market.types() == {"subscribe"}  # replay only, nothing else on the wire

    async def test_replay_survives_failed_reconnect_attempts_and_repeated_drops(
        self, rrig: ReconnectRig
    ) -> None:
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):
            rrig.fail_next_connects = 2  # the first two redials are refused
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            rrig.drop()
            await rrig.reconnected(3, {BOOK_PAIR})

    async def test_exited_subscriptions_are_not_resubscribed(self, rrig: ReconnectRig) -> None:
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):
            async with await rrig.gw.subscribe_orderbook(OTHER, lambda _: None):
                pass
            async with await rrig.gw.subscribe_trades(PAIR, lambda _: None):
                pass
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            await asyncio.sleep(0.05)  # let any (wrong) further replay frames arrive
            assert rrig.market.wire() == {BOOK_PAIR}


# ---------------------------------------------------------------------------
# B. Delivery resumes, gap_before marks the discontinuity
# ---------------------------------------------------------------------------


class TestGapAfterReconnect:
    async def test_resync_snapshot_is_flagged_and_delivery_resumes_for_every_pair(
        self, rrig: ReconnectRig
    ) -> None:
        book: list[OrderBookUpdate] = []
        other: list[OrderBookUpdate] = []
        trades: list[TradeEvent] = []
        async with (
            await rrig.gw.subscribe_orderbook(PAIR, book.append),
            await rrig.gw.subscribe_orderbook(OTHER, other.append),
            await rrig.gw.subscribe_trades(PAIR, trades.append),
        ):
            rrig.market.push_text(l2(1, "snapshot", SNAP))
            rrig.market.push_text(l2(2, "update", [("bid", "50000.00", "2")]))
            await until(lambda: len(book) >= 2, WAIT)
            assert [u.gap_before for u in book] == [False, False]

            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR, BOOK_OTHER, TRADES_PAIR})
            rrig.push(l2(1, "snapshot", SNAP))  # sequence_num restarts on a new connection
            rrig.push(l2(2, "snapshot", SNAP, product=OTHER))
            rrig.push(l2(3, "update", [("bid", "50000.00", "3")]))
            rrig.push(trades_frame(4, [trade("t-9", "BUY", "50000", "1", "2026-11-28T16:28:10Z")]))
            await until(lambda: len(book) >= 4 and len(other) >= 1 and len(trades) >= 1, WAIT)

        assert book[2].is_snapshot is True
        assert book[2].gap_before is True
        assert other[0].is_snapshot is True
        assert other[0].gap_before is True
        assert book[3].is_snapshot is False
        assert book[3].gap_before is False  # contiguous again: only the first one is flagged
        assert trades[0].exchange_trade_id == "t-9"

    async def test_bare_update_as_first_frame_after_reconnect_is_flagged(
        self, rrig: ReconnectRig
    ) -> None:
        book: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, book.append):
            rrig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(book) >= 1, WAIT)
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            rrig.push(l2(1, "update", [("bid", "50000.00", "2")]))
            rrig.push(l2(2, "update", [("bid", "50000.00", "3")]))
            await until(lambda: len(book) >= 3, WAIT)
        assert [u.gap_before for u in book[1:]] == [True, False]

    async def test_every_reconnect_flags_its_first_update(self, rrig: ReconnectRig) -> None:
        book: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, book.append):
            rrig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(book) >= 1, WAIT)
            for generation in (2, 3):
                rrig.drop()
                await rrig.reconnected(generation, {BOOK_PAIR})
                rrig.push(l2(1, "snapshot", SNAP))
                rrig.push(l2(2, "update", [("bid", "50000.00", "2")]))
                await until(lambda n=2 * generation - 1: len(book) >= n, WAIT)
        assert [u.gap_before for u in book] == [False, True, False, True, False]

    async def test_subscription_entered_after_a_reconnect_has_no_gap(
        self, rrig: ReconnectRig
    ) -> None:
        book: list[OrderBookUpdate] = []
        rrig.drop()
        await until(lambda: len(rrig.all_markets) >= 2 and rrig.gw._ws.is_connected, WAIT)
        async with await rrig.gw.subscribe_orderbook(PAIR, book.append):
            rrig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(book) >= 1, WAIT)
        assert book[0].is_snapshot is True
        assert book[0].gap_before is False


# ---------------------------------------------------------------------------
# C. Rejected subscribes fail the context
# ---------------------------------------------------------------------------


class TestSubscribeRejection:
    async def test_rejected_book_subscribe_raises_on_entry(self, rrig: ReconnectRig) -> None:
        rrig.responder = _responder()
        ctx = await rrig.gw.subscribe_orderbook(BAD, lambda _: None)
        with pytest.raises(SubscriptionRejectedError, match=BAD):
            async with ctx:
                pytest.fail("a rejected subscribe must not enter the context")

    async def test_rejected_trades_subscribe_raises_on_entry(self, rrig: ReconnectRig) -> None:
        rrig.responder = _responder()
        ctx = await rrig.gw.subscribe_trades(BAD, lambda _: None)
        with pytest.raises(SubscriptionRejectedError, match=BAD):
            async with ctx:
                pytest.fail("a rejected subscribe must not enter the context")

    async def test_accepted_subscribes_still_enter_and_deliver(self, rrig: ReconnectRig) -> None:
        rrig.responder = _responder()
        book: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, book.append):
            rrig.push(l2(7, "snapshot", SNAP))
            await until(lambda: len(book) >= 1, WAIT)
        assert book[0].is_snapshot is True

    async def test_rejection_leaves_other_subscriptions_working(self, rrig: ReconnectRig) -> None:
        rrig.responder = _responder()
        good: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, good.append):
            with pytest.raises(SubscriptionRejectedError):
                async with await rrig.gw.subscribe_orderbook(BAD, lambda _: None):
                    pass
            rrig.push(l2(9, "snapshot", SNAP))
            await until(lambda: len(good) >= 1, WAIT)

    async def test_rejected_subscription_is_never_replayed_after_a_reconnect(
        self, rrig: ReconnectRig
    ) -> None:
        rrig.responder = _responder()
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):
            with pytest.raises(SubscriptionRejectedError):
                async with await rrig.gw.subscribe_orderbook(BAD, lambda _: None):
                    pass
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            await asyncio.sleep(0.05)  # let any (wrong) further replay frames arrive
            assert ("level2", BAD) not in rrig.market.wire()
