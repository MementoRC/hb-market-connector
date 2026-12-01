"""Acceptance tests (#373): a Coinbase in-session sequence gap resyncs the book.

RED step. Coinbase sends an ``l2_data`` snapshot only on (re)subscribe, so after an in-session
``sequence_num`` discontinuity (not a reconnect) no snapshot would ever arrive. Decision (matches
Kraken's checksum resync): AUTO-RESYNC. Every test drives a real, started ``CoinbaseGateway``
through ``WsConnectorBase._listen_loop`` with raw JSON text frames; only the socket is faked.
Assertions are on emitted events and on the frames sent on the market socket.

Pinned contract:

* On a gap while a book subscription for product P is active, updates for P stop being emitted:
  every ``l2_data`` update of P is dropped until the resync snapshot arrives.
* Exactly one ``unsubscribe`` then one ``subscribe`` frame
  ``{"type": ..., "product_ids": [P], "channel": "level2"}`` is sent per resync. Further gaps
  while a resync is pending send nothing more.
* The next ``l2_data`` snapshot of P is emitted with ``is_snapshot=True`` and ``gap_before=True``;
  updates after it are emitted normally with ``gap_before=False``.
* ``sequence_num`` is per connection, so a gap affects every book product subscribed on the
  connection: each one resyncs (one frame pair each). Trades are untouched: no frames, no drops.
* A context that exits while its resync is pending gets no further frames; its exit unsubscribe
  is still sent, and a late snapshot is not delivered to it.
* Reconnect (#372) is unchanged: exactly one ``subscribe`` per product on the new socket, no
  unsubscribe, and the first book update after it carries ``gap_before=True`` and is emitted.
"""
# ruff: noqa: F811  (the imported fixtures are re-requested by name as test arguments)

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from tests.exchanges.coinbase.unit.test_reconnect_368_pr4 import (  # noqa: F401
    BOOK_OTHER,
    BOOK_PAIR,
    rrig,
)
from tests.exchanges.coinbase.unit.test_stream_conformance_368 import (  # noqa: F401
    OTHER,
    PAIR,
    SNAP,
    heartbeat,
    l2,
    private_pem,
    rig,
    trade,
    trades_frame,
    until,
)

if TYPE_CHECKING:
    from market_connector.primitives import OrderBookUpdate, TradeEvent
    from tests.exchanges.coinbase.unit.test_reconnect_368_pr4 import ReconnectRig
    from tests.exchanges.coinbase.unit.test_stream_conformance_368 import FakeWs, Rig

WAIT = 1.0
SETTLE = 0.05
BID = [("bid", "50000.00", "2")]
OTHER_SNAP = [("bid", "3000", "1")]


def level2_frames(ws: FakeWs, product: str | None = None) -> list[tuple[str, str]]:
    """``(type, product)`` of every level2 subscribe/unsubscribe frame sent on *ws*, in order."""
    out: list[tuple[str, str]] = []
    for frame in map(json.loads, ws.sent):
        if frame.get("channel") != "level2" or frame.get("type") not in {
            "subscribe",
            "unsubscribe",
        }:
            continue
        for p in frame["product_ids"]:
            if product in (None, p):
                out.append((frame["type"], p))
    return out


def channel_frames(ws: FakeWs, channel: str) -> list[dict[str, Any]]:
    return [f for f in map(json.loads, ws.sent) if f.get("channel") == channel]


# ---------------------------------------------------------------------------
# A. Single product: drop until the resync snapshot, one frame pair
# ---------------------------------------------------------------------------


class TestGapResync:
    async def test_gap_drops_updates_and_sends_one_unsubscribe_subscribe_pair(
        self, rig: Rig
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(2, "update", BID))
            await until(lambda: len(out) >= 2, WAIT)
            rig.push(l2(4, "update", BID))  # 3 lost: in-session gap
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            rig.push(l2(5, "update", BID))
            rig.push(l2(6, "update", BID))
            await asyncio.sleep(SETTLE)
            assert [u.venue_seq for u in out] == [1, 2]  # nothing emitted for the gap or after
            assert level2_frames(rig.market, PAIR) == [
                ("subscribe", PAIR),
                ("unsubscribe", PAIR),
                ("subscribe", PAIR),
            ]

    async def test_resync_frames_have_the_documented_wire_shape(self, rig: Rig) -> None:
        async with await rig.gw.subscribe_orderbook(PAIR, lambda _: None):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(3, "update", BID))
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            frames = [json.loads(s) for s in rig.market.sent]
        assert frames[-2:] == [
            {"type": "unsubscribe", "product_ids": [PAIR], "channel": "level2"},
            {"type": "subscribe", "product_ids": [PAIR], "channel": "level2"},
        ]

    async def test_resync_snapshot_is_flagged_and_later_updates_are_normal(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(3, "update", BID))  # gap
            rig.push(l2(4, "update", BID))  # dropped: resync pending
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            rig.push(l2(5, "snapshot", SNAP))  # the venue's answer to the resubscribe
            rig.push(l2(6, "update", [("offer", "50001.00", "9")]))
            await until(lambda: len(out) >= 3, WAIT)
            await asyncio.sleep(SETTLE)
        assert [u.venue_seq for u in out] == [1, 5, 6]
        assert out[1].is_snapshot is True
        assert out[1].gap_before is True
        assert out[2].is_snapshot is False
        assert out[2].gap_before is False

    async def test_gap_seen_on_a_non_book_frame_also_resyncs(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1, WAIT)
            rig.push(heartbeat(3))  # 2 lost, seen on a heartbeat
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            rig.push(l2(4, "update", BID))  # dropped
            await asyncio.sleep(SETTLE)
            assert len(out) == 1
            rig.push(l2(5, "snapshot", SNAP))
            await until(lambda: len(out) >= 2, WAIT)
        assert out[1].is_snapshot is True
        assert out[1].gap_before is True

    async def test_repeated_gaps_while_resync_is_pending_send_no_more_frames(
        self, rig: Rig
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(3, "update", BID))  # gap #1: triggers the resync
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            rig.push(l2(7, "update", BID))  # gap #2
            rig.push(l2(7, "update", BID))  # repeated number: gap #3
            rig.push(heartbeat(2))  # backward: gap #4
            await asyncio.sleep(SETTLE)
            assert len(level2_frames(rig.market, PAIR)) == 3
            assert len(out) == 1
            rig.push(l2(3, "snapshot", SNAP))
            await until(lambda: len(out) >= 2, WAIT)
        assert out[1].gap_before is True

    async def test_a_second_gap_after_resync_completes_resyncs_again(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(3, "update", BID))
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            rig.push(l2(4, "snapshot", SNAP))
            await until(lambda: len(out) >= 2, WAIT)
            rig.push(l2(9, "update", BID))  # new gap after the first resync finished
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 5, WAIT)
            rig.push(l2(10, "snapshot", SNAP))
            await until(lambda: len(out) >= 3, WAIT)
        assert [t for t, _ in level2_frames(rig.market, PAIR)] == [
            "subscribe",
            "unsubscribe",
            "subscribe",
            "unsubscribe",
            "subscribe",
            "unsubscribe",  # the exit's own unsubscribe
        ]
        assert [u.gap_before for u in out] == [False, True, True]
        assert [u.is_snapshot for u in out] == [True, True, True]

    async def test_contiguous_sequence_sends_no_resync_frames(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(heartbeat(2))
            rig.push(l2(3, "update", BID))
            await until(lambda: len(out) >= 2, WAIT)
            await asyncio.sleep(SETTLE)
            assert level2_frames(rig.market) == [("subscribe", PAIR)]


# ---------------------------------------------------------------------------
# B. Several products on one connection, and trades
# ---------------------------------------------------------------------------


class TestGapAcrossProducts:
    async def test_every_subscribed_book_product_resyncs_once(self, rig: Rig) -> None:
        book: list[OrderBookUpdate] = []
        other: list[OrderBookUpdate] = []
        async with (
            await rig.gw.subscribe_orderbook(PAIR, book.append),
            await rig.gw.subscribe_orderbook(OTHER, other.append),
        ):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(2, "snapshot", OTHER_SNAP, product=OTHER))
            await until(lambda: len(book) >= 1 and len(other) >= 1, WAIT)
            rig.push(l2(4, "update", BID))  # gap: sequence_num is per connection
            await until(lambda: len(level2_frames(rig.market)) >= 6, WAIT)
            rig.push(l2(5, "update", BID))
            rig.push(l2(6, "update", [("bid", "3000", "2")], product=OTHER))
            await asyncio.sleep(SETTLE)
            assert len(book) == 1  # both products stopped emitting
            assert len(other) == 1
            for product in (PAIR, OTHER):
                assert level2_frames(rig.market, product) == [
                    ("subscribe", product),
                    ("unsubscribe", product),
                    ("subscribe", product),
                ]
            rig.push(l2(7, "snapshot", SNAP))
            rig.push(l2(8, "snapshot", OTHER_SNAP, product=OTHER))
            rig.push(l2(9, "update", [("bid", "3000", "3")], product=OTHER))
            await until(lambda: len(book) >= 2 and len(other) >= 3, WAIT)
        assert book[1].is_snapshot is True
        assert book[1].gap_before is True
        assert other[1].is_snapshot is True
        assert other[1].gap_before is True
        assert other[2].gap_before is False

    async def test_trades_keep_flowing_through_a_gap_and_get_no_frames(self, rig: Rig) -> None:
        book: list[OrderBookUpdate] = []
        trades: list[TradeEvent] = []
        async with (
            await rig.gw.subscribe_orderbook(PAIR, book.append),
            await rig.gw.subscribe_trades(PAIR, trades.append),
        ):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(book) >= 1, WAIT)
            rig.push(trades_frame(3, [trade("t-1", "BUY", "50000", "1", "2026-11-28T16:28:10Z")]))
            await until(lambda: len(trades) >= 1, WAIT)  # the gap frame itself carries a trade
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
            rig.push(trades_frame(4, [trade("t-2", "SELL", "50001", "2", "2026-11-28T16:28:11Z")]))
            rig.push(l2(5, "update", BID))  # dropped: book resync pending
            await until(lambda: len(trades) >= 2, WAIT)
            await asyncio.sleep(SETTLE)
            assert [t.exchange_trade_id for t in trades] == ["t-1", "t-2"]
            assert len(book) == 1
            assert [f["type"] for f in channel_frames(rig.market, "market_trades")] == ["subscribe"]


# ---------------------------------------------------------------------------
# C. Context exit while the resync is pending
# ---------------------------------------------------------------------------


class TestExitWhilePending:
    async def test_exit_sends_its_unsubscribe_then_nothing_more(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(3, "update", BID))  # gap: resync pending, snapshot never arrives
            await until(lambda: len(level2_frames(rig.market, PAIR)) >= 3, WAIT)
        sent_at_exit = list(rig.market.sent)
        assert level2_frames(rig.market, PAIR) == [
            ("subscribe", PAIR),
            ("unsubscribe", PAIR),
            ("subscribe", PAIR),
            ("unsubscribe", PAIR),  # the exit's own unsubscribe
        ]
        rig.push(l2(4, "snapshot", SNAP))  # the late resync answer
        rig.push(l2(9, "update", BID))  # and another gap
        await asyncio.sleep(SETTLE)
        assert rig.market.sent == sent_at_exit  # no resync frames for an exited context
        assert len(out) == 1  # the late snapshot is not delivered either

    async def test_exit_of_one_context_does_not_resync_the_other_product_again(
        self, rig: Rig
    ) -> None:
        other: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(OTHER, other.append):
            async with await rig.gw.subscribe_orderbook(PAIR, lambda _: None):
                rig.push(l2(1, "snapshot", SNAP))
                rig.push(l2(3, "update", BID))  # gap: both resync
                await until(lambda: len(level2_frames(rig.market)) >= 6, WAIT)
            await asyncio.sleep(SETTLE)
            # PAIR's exit adds only its own unsubscribe; OTHER is still pending, untouched.
            assert level2_frames(rig.market, OTHER) == [
                ("subscribe", OTHER),
                ("unsubscribe", OTHER),
                ("subscribe", OTHER),
            ]
            assert level2_frames(rig.market, PAIR)[-1] == ("unsubscribe", PAIR)
            rig.push(l2(4, "snapshot", OTHER_SNAP, product=OTHER))
            await until(lambda: len(other) >= 1, WAIT)
        assert other[0].gap_before is True


# ---------------------------------------------------------------------------
# D. Reconnect (#372) is unchanged
# ---------------------------------------------------------------------------


class TestReconnectUnchanged:
    async def test_reconnect_sends_exactly_one_subscribe_per_product_and_no_unsubscribe(
        self, rrig: ReconnectRig
    ) -> None:
        async with (
            await rrig.gw.subscribe_orderbook(PAIR, lambda _: None),
            await rrig.gw.subscribe_orderbook(OTHER, lambda _: None),
        ):
            rrig.push(l2(1, "snapshot", SNAP))
            await asyncio.sleep(SETTLE)
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR, BOOK_OTHER})
            await asyncio.sleep(SETTLE)
            for product in (PAIR, OTHER):
                assert level2_frames(rrig.market, product) == [("subscribe", product)]

    async def test_reconnect_with_a_resync_pending_replays_once_per_product(
        self, rrig: ReconnectRig
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with (
            await rrig.gw.subscribe_orderbook(PAIR, out.append),
            await rrig.gw.subscribe_orderbook(OTHER, lambda _: None),
        ):
            rrig.push(l2(1, "snapshot", SNAP))
            rrig.push(l2(3, "update", BID))  # gap on the first socket: resync pending
            await until(lambda: len(level2_frames(rrig.market)) >= 6, WAIT)
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR, BOOK_OTHER})
            await asyncio.sleep(SETTLE)
            for product in (PAIR, OTHER):
                assert level2_frames(rrig.market, product) == [("subscribe", product)]
            rrig.push(l2(1, "snapshot", SNAP))  # sequence_num restarts on a new connection
            rrig.push(l2(2, "update", BID))
            await until(lambda: len(out) >= 3, WAIT)
        assert [u.is_snapshot for u in out[1:]] == [True, False]
        assert [u.gap_before for u in out[1:]] == [True, False]

    async def test_bare_update_after_reconnect_is_still_emitted_with_gap(
        self, rrig: ReconnectRig
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, out.append):
            rrig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1, WAIT)
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            rrig.push(l2(1, "update", BID))
            rrig.push(l2(2, "update", BID))
            await until(lambda: len(out) >= 3, WAIT)
            await asyncio.sleep(SETTLE)
            assert level2_frames(rrig.market, PAIR) == [("subscribe", PAIR)]  # no in-session resync
        assert [u.gap_before for u in out[1:]] == [True, False]

    async def test_in_session_gap_after_a_reconnect_resyncs_on_the_new_socket(
        self, rrig: ReconnectRig
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with await rrig.gw.subscribe_orderbook(PAIR, out.append):
            rrig.drop()
            await rrig.reconnected(2, {BOOK_PAIR})
            rrig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1, WAIT)
            rrig.push(l2(3, "update", BID))  # gap on the new connection
            await until(lambda: len(level2_frames(rrig.market, PAIR)) >= 3, WAIT)
            rrig.push(l2(4, "snapshot", SNAP))
            await until(lambda: len(out) >= 2, WAIT)
        assert [t for t, _ in level2_frames(rrig.market, PAIR)] == [
            "subscribe",
            "unsubscribe",
            "subscribe",
            "unsubscribe",  # the exit's own unsubscribe
        ]
        assert out[1].gap_before is True
