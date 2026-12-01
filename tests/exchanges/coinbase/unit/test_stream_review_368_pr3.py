"""Review follow-ups for #368 PR 3 (#371), driven through the live listen loop.

Raw JSON frames go through a real started ``CoinbaseGateway``; only the socket is faked.
"""
# ruff: noqa: F811  (the imported ``rig`` fixture is re-requested by name as a test argument)

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from tests.exchanges.coinbase.unit.test_stream_conformance_368 import (  # noqa: F401
    OTHER,
    PAIR,
    SNAP,
    T1,
    T2,
    Rig,
    _ns,
    envelope,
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


def _frames(rig_: Rig, type_: str) -> list[dict[str, Any]]:
    parsed = [json.loads(s) for s in rig_.market.sent]
    return [f for f in parsed if f.get("type") == type_]


class TestSharedProductUnsubscribe:
    async def test_leaving_one_of_two_contexts_keeps_the_other_alive(self, rig: Rig) -> None:
        first: list[OrderBookUpdate] = []
        second: list[OrderBookUpdate] = []
        ctx_a = await rig.gw.subscribe_orderbook(PAIR, first.append)
        ctx_b = await rig.gw.subscribe_orderbook(PAIR, second.append)
        async with ctx_b:
            async with ctx_a:
                pass
            # Only the last context for this product may unsubscribe on the wire.
            assert _frames(rig, "unsubscribe") == []
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(second) >= 1)
        assert len(_frames(rig, "unsubscribe")) == 1

    async def test_other_product_keeps_its_wire_subscription(self, rig: Rig) -> None:
        a: list[OrderBookUpdate] = []
        b: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(OTHER, b.append):
            async with await rig.gw.subscribe_orderbook(PAIR, a.append):
                pass
            unsub = _frames(rig, "unsubscribe")
            assert [f["product_ids"] for f in unsub] == [[PAIR]]


class TestHandlerIsolation:
    async def test_raising_handler_does_not_starve_later_subscribers(self, rig: Rig) -> None:
        got: list[OrderBookUpdate] = []

        def boom(_: Any) -> None:
            raise RuntimeError("handler failure")

        async with (
            await rig.gw.subscribe_orderbook(PAIR, boom),
            await rig.gw.subscribe_orderbook(PAIR, got.append),
        ):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(got) >= 1)


class TestGapBaselines:
    async def test_gap_between_entry_and_first_book_frame_is_flagged(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(heartbeat(1))
            rig.push(heartbeat(3))  # 2 lost, before any book frame
            rig.push(l2(4, "snapshot", SNAP))
            await until(lambda: len(out) >= 1)
        assert out[0].gap_before is True

    async def test_gap_after_reconnect_is_flagged_even_after_earlier_gaps(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            # superseded by #373: in-session gap triggers resync
            rig.push(l2(3, "update", [("bid", "50000.00", "2")]))  # gap #1: dropped, resync
            rig.push(l2(4, "snapshot", SNAP))  # resync snapshot
            await until(lambda: len(out) >= 2)
            # New connection: the auth hook restarts sequence tracking.
            await rig.gw._ws_auth.on_connected(None)  # type: ignore[arg-type]
            rig.push(heartbeat(1))
            rig.push(heartbeat(3))  # gap on the new connection, seen on a non-book frame
            rig.push(l2(4, "snapshot", SNAP))
            await until(lambda: len(out) >= 3)
        assert out[2].gap_before is True


class TestAckHousekeeping:
    async def test_acks_do_not_pile_up_across_open_close_cycles(self, rig: Rig) -> None:
        seen: list[OrderBookUpdate] = []
        for i in range(5):
            async with await rig.gw.subscribe_orderbook(PAIR, seen.append):
                ack = envelope(2 * i + 1, "subscriptions", [{"subscriptions": {"level2": [PAIR]}}])
                rig.push(ack)
                rig.push(l2(2 * i + 2, "snapshot", SNAP))
                await until(lambda n=i + 1: len(seen) >= n)  # ack is processed before this frame
        # Closing a context drains whatever acknowledgments have arrived.
        assert rig.gw._ws.management_messages.qsize() == 0


class TestTradeTimestampStrict:
    async def test_float_timestamp_is_the_trade_time_not_the_envelope_time(self, rig: Rig) -> None:
        out: list[TradeEvent] = []
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(
                trades_frame(
                    1,
                    [trade("t-1", "BUY", "1", "1", T1), trade("t-2", "SELL", "1", "1", T2)],
                    ts="2026-11-28T16:28:11.000000000Z",
                )
            )
            await until(lambda: len(out) >= 2)
        expected = (
            _ns("2026-11-28T16:28:10", "123456789"),
            _ns("2026-11-28T16:28:10", "999999999"),
        )
        for evt, ns in zip(out, expected, strict=True):
            assert evt.timestamp == pytest.approx(ns / 1e9, rel=0, abs=1e-6)
