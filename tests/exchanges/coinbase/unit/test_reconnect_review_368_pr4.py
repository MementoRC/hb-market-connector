"""Review follow-ups for #368 PR 4 (#372), driven through a real started ``CoinbaseGateway``.

Every scenario goes through the live listen loop and a real reconnect (``ReconnectRig`` from the
frozen PR 4 spec); only the socket is faked.
"""
# ruff: noqa: F811  (the imported fixtures are re-requested by name as test arguments)

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

from market_connector.exceptions import SubscriptionRejectedError
from market_connector.exchanges.coinbase.mixins.subscriptions import _Subscription
from tests.exchanges.coinbase.unit.test_reconnect_368_pr4 import (  # noqa: F401
    BAD,
    BOOK_OTHER,
    BOOK_PAIR,
    TRADES_PAIR,
    WAIT,
    DropWs,
    ReconnectRig,
    _responder,
    rrig,
)
from tests.exchanges.coinbase.unit.test_stream_conformance_368 import (  # noqa: F401
    OTHER,
    PAIR,
    SNAP,
    envelope,
    l2,
    private_pem,
    until,
)

if TYPE_CHECKING:
    import pytest

    from market_connector.primitives import OrderBookUpdate


def _error(product: str) -> dict[str, Any]:
    return {
        "type": "error",
        "message": "failed to subscribe",
        "reason": f"invalid product_id: {product}",
    }


def _ack(seq: int, product: str) -> dict[str, Any]:
    return envelope(seq, "subscriptions", [{"subscriptions": {"level2": [product]}}])


def _entries(rig_: ReconnectRig, channel: str = "l2_data") -> dict[int, Any]:
    return vars(rig_.gw).get("_md_fanout", {}).get(channel, {})


def _subscribe_frames(sock: DropWs) -> list[tuple[str, str]]:
    """Every subscribe frame sent on *sock*, in order, duplicates kept."""
    return [
        (f["channel"], p)
        for f in map(json.loads, sock.sent)
        if f.get("type") == "subscribe"
        for p in f["product_ids"]
    ]


async def _try_enter(ctx: Any) -> str:
    try:
        await ctx.__aenter__()
    except SubscriptionRejectedError:
        return "rejected"
    return "entered"


class TestConcurrentReplies:
    async def test_reply_for_one_pending_subscribe_never_answers_another(
        self, rrig: ReconnectRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_Subscription, "ack_wait", 1.0)
        good = await rrig.gw.subscribe_orderbook(PAIR, lambda _: None)
        bad = await rrig.gw.subscribe_orderbook(BAD, lambda _: None)
        task_good = asyncio.create_task(_try_enter(good))
        task_bad = asyncio.create_task(_try_enter(bad))
        await until(lambda: {BOOK_PAIR, ("level2", BAD)} <= rrig.market.wire(), WAIT)
        # Out of order: the rejection of the SECOND subscribe arrives first.
        rrig.push(_error(BAD))
        rrig.push(_ack(1, PAIR))
        assert await asyncio.wait_for(task_bad, WAIT) == "rejected"
        assert await asyncio.wait_for(task_good, WAIT) == "entered"
        assert [p for p, _ in _entries(rrig).values()] == [PAIR]
        await good.__aexit__(None, None, None)

    async def test_ack_of_another_product_does_not_accept_a_pending_subscribe(
        self, rrig: ReconnectRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_Subscription, "ack_wait", 0.3)
        a = await rrig.gw.subscribe_orderbook(PAIR, lambda _: None)
        b = await rrig.gw.subscribe_orderbook(BAD, lambda _: None)
        task_a = asyncio.create_task(_try_enter(a))
        task_b = asyncio.create_task(_try_enter(b))
        await until(lambda: {BOOK_PAIR, ("level2", BAD)} <= rrig.market.wire(), WAIT)
        rrig.push(_ack(1, PAIR))
        await asyncio.sleep(0.05)
        assert not task_a.done() or task_a.result() == "entered"
        assert not task_b.done()  # PAIR's ack must not release BAD's waiter
        rrig.push(_error(BAD))
        assert await asyncio.wait_for(task_b, WAIT) == "rejected"
        assert await asyncio.wait_for(task_a, WAIT) == "entered"
        await a.__aexit__(None, None, None)


class TestLateAndReplayRejection:
    async def test_rejection_after_ack_wait_drops_the_route_and_the_replay(
        self, rrig: ReconnectRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_Subscription, "ack_wait", 0.05)
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):  # silence: enters
            rrig.push(_error(PAIR))  # the venue rejects it only later
            await until(lambda: not _entries(rrig), WAIT)
            assert ("l2_data", None) not in rrig.gw._ws._routing_table
            rrig.drop()
            await rrig.reconnected(2, set())
            await asyncio.sleep(0.05)
            assert rrig.market.wire() == set()

    async def test_rejected_replay_is_dropped_and_not_replayed_again(
        self, rrig: ReconnectRig
    ) -> None:
        reply = _responder()
        reject = {"on": False}

        def responder(frame: dict[str, Any]) -> dict[str, Any] | None:
            if frame.get("type") == "subscribe" and reject["on"]:
                return _error(frame["product_ids"][0])
            return reply(frame)

        rrig.responder = responder
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):
            reject["on"] = True
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            await until(lambda: not _entries(rrig), WAIT)  # the rejected replay is surfaced
            rrig.drop()
            await rrig.reconnected(3, set())
            await asyncio.sleep(0.05)
            assert rrig.market.wire() == set()

    async def test_replay_acknowledgments_do_not_accumulate(self, rrig: ReconnectRig) -> None:
        rrig.responder = _responder()
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):
            for generation in (2, 3, 4):
                rrig.drop()
                await rrig.reconnected(generation, {BOOK_PAIR})
                await until(lambda: rrig.gw._ws.management_messages.qsize() == 0, WAIT)
            await asyncio.sleep(0.05)
            assert rrig.gw._ws.management_messages.qsize() == 0


class TestReplayCoordination:
    async def test_context_exiting_during_replay_is_not_replayed(
        self, rrig: ReconnectRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hook: list[Any] = []
        original_send = DropWs.send

        async def slow_send(self: DropWs, data: str) -> None:
            await original_send(self, data)
            if hook:
                hook.pop()()  # fires once, right after the first frame goes out
            await asyncio.sleep(0.01)  # yield: other tasks run while the replay is in flight

        monkeypatch.setattr(DropWs, "send", slow_send)
        ctx_pair = await rrig.gw.subscribe_orderbook(PAIR, lambda _: None)
        ctx_other = await rrig.gw.subscribe_orderbook(OTHER, lambda _: None)
        leaving: list[asyncio.Task[None]] = []
        async with ctx_pair:
            await ctx_other.__aenter__()

            def leave() -> None:
                leaving.append(asyncio.create_task(ctx_other.__aexit__(None, None, None)))

            hook.append(leave)  # the replay sends BTC-USD first, then ETH-USD
            rrig.drop()
            await until(lambda: leaving, WAIT)
            await asyncio.gather(*leaving)
            await rrig.reconnected(2, {BOOK_PAIR})
            await asyncio.sleep(0.05)
            assert BOOK_OTHER not in rrig.market.wire()

    async def test_open_context_keeps_receiving_after_gateway_stop_and_start(
        self, rrig: ReconnectRig
    ) -> None:
        book: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, book.append):
            await rrig.gw.stop()
            await rrig.gw.start()
            await rrig.reconnected(2, {BOOK_PAIR})
            rrig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(book) >= 1, WAIT)
        assert book[0].is_snapshot is True


class TestExactReplay:
    async def test_each_active_subscription_is_replayed_exactly_once_per_reconnect(
        self, rrig: ReconnectRig
    ) -> None:
        async with (
            await rrig.gw.subscribe_orderbook(PAIR, lambda _: None),
            await rrig.gw.subscribe_orderbook(PAIR, lambda _: None),  # same product twice
            await rrig.gw.subscribe_orderbook(OTHER, lambda _: None),
            await rrig.gw.subscribe_trades(PAIR, lambda _: None),
        ):
            for generation in (2, 3):
                rrig.drop()
                await rrig.reconnected(generation, {BOOK_PAIR, BOOK_OTHER, TRADES_PAIR})
                await asyncio.sleep(0.05)
                assert sorted(_subscribe_frames(rrig.market)) == sorted(
                    [BOOK_PAIR, BOOK_OTHER, TRADES_PAIR]
                )


class TestPromptAcceptance:
    async def test_acknowledged_subscribe_enters_without_waiting_out_ack_wait(
        self, rrig: ReconnectRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_Subscription, "ack_wait", 2.0)
        rrig.responder = _responder()
        started = time.monotonic()
        async with await rrig.gw.subscribe_orderbook(PAIR, lambda _: None):
            assert time.monotonic() - started < 1.0
