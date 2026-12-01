"""Acceptance tests (#368, PR 2): Kraken streams conform to MarketDataGateway.

Pinned decisions:

* Clock: ``host._now_ns`` (``() -> int``), class default ``staticmethod(time.time_ns)``.
* Trade id: ``f"{trade_time_string}-{index}"`` with ``index`` the 0-based position in the batch
  frame, e.g. ``"1534614057.321597-0"``.
* A checksum-mismatching update is itself NOT emitted; later updates are dropped until the next
  snapshot; exactly one resubscribe (a new ``subscribe`` frame for the pair) is sent per mismatch.
* The first snapshot has ``gap_before=False``; the snapshot after a mismatch has
  ``gap_before=True``; updates after that snapshot flow again with ``gap_before=False``.
* ``trading_pair`` on emitted primitives is the subscribed pair string (``"XBT/USD"``).
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

import pytest

from market_connector.exceptions import GatewayNotStartedError
from market_connector.primitives import OrderBookUpdate, TradeEvent, TradeType
from market_connector.testing.contract import MarketDataSubscriptionContract
from tests.exchanges.kraken.unit.stream_helpers import (
    FIXED_NS,
    PAIR,
    SNAP_ASKS,
    SNAP_BIDS,
    TRADE_FRAME,
    BookFeed,
    Host,
    MockWs,
    settle,
    wait_until,
)

D = Decimal


def _rig(now_ns: Any = lambda: FIXED_NS) -> tuple[Host, MockWs]:
    ws = MockWs()
    return Host(ws, now_ns), ws


# ---------------------------------------------------------------------------
# A. Order book primitives
# ---------------------------------------------------------------------------


class TestOrderBookSnapshot:
    async def test_snapshot_emits_primitive_with_all_levels(self) -> None:
        host, ws = _rig()
        out: list[OrderBookUpdate] = []
        feed = BookFeed()
        async with await host.subscribe_orderbook(PAIR, out.append, depth=25):
            ws.deliver("book-25", PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        assert len(out) == 1
        snap = out[0]
        assert isinstance(snap, OrderBookUpdate)
        assert snap.is_snapshot is True
        assert snap.gap_before is False
        assert snap.trading_pair == PAIR
        assert snap.asks == [
            (D("5541.30000"), D("2.50700000")),
            (D("5541.80000"), D("0.33000000")),
            (D("5542.70000"), D("0.64700000")),
        ]
        assert snap.bids == [
            (D("5541.20000"), D("1.52900000")),
            (D("5539.90000"), D("0.30000000")),
            (D("5539.50000"), D("5.00000000")),
        ]

    async def test_snapshot_timestamps_and_seq(self) -> None:
        host, ws = _rig(lambda: FIXED_NS)
        out: list[OrderBookUpdate] = []
        async with await host.subscribe_orderbook(PAIR, out.append):
            ws.deliver("book-25", PAIR, BookFeed().snapshot(SNAP_ASKS, SNAP_BIDS))
        snap = out[0]
        assert snap.recv_ts_ns == FIXED_NS
        # max level timestamp in the frame: 1534614248.765567 s, exact (no float rounding)
        assert snap.exch_ts_ns == 1534614248765567000
        assert snap.venue_seq is None

    async def test_exch_ts_ns_is_exact_for_float_hostile_timestamp(self) -> None:
        host, ws = _rig()
        out: list[OrderBookUpdate] = []
        asks = [["100.00000", "1.00000000", "1534614248.000000001"]]
        bids = [["99.00000", "1.00000000", "1534614248.1"]]
        async with await host.subscribe_orderbook(PAIR, out.append):
            ws.deliver("book-25", PAIR, BookFeed().snapshot(asks, bids))
        assert out[0].exch_ts_ns == 1534614248100000000
        host2, ws2 = _rig()
        out2: list[OrderBookUpdate] = []
        async with await host2.subscribe_orderbook(PAIR, out2.append):
            ws2.deliver(
                "book-25",
                PAIR,
                BookFeed().snapshot([["100.00000", "1.00000000", "1534614248.000000001"]], []),
            )
        assert out2[0].exch_ts_ns == 1534614248000000001

    async def test_recv_ts_ns_defaults_to_time_time_ns(self) -> None:
        ws = MockWs()
        host = Host(ws)  # no clock override: the mixin default must be used
        out: list[OrderBookUpdate] = []
        before = time.time_ns()
        async with await host.subscribe_orderbook(PAIR, out.append):
            ws.deliver("book-25", PAIR, BookFeed().snapshot(SNAP_ASKS, SNAP_BIDS))
        after = time.time_ns()
        assert out[0].recv_ts_ns is not None
        assert before <= out[0].recv_ts_ns <= after

    async def test_depth_kwarg_selects_channel(self) -> None:
        host, ws = _rig()
        out: list[OrderBookUpdate] = []
        feed = BookFeed(depth=10)
        async with await host.subscribe_orderbook(PAIR, out.append, depth=10):
            ws.deliver("book-10", PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        assert len(out) == 1
        assert ws.subscribe_frames("book")[0]["subscription"]["depth"] == 10

    async def test_control_frames_do_not_emit(self) -> None:
        host, ws = _rig()
        out: list[Any] = []
        async with await host.subscribe_orderbook(PAIR, out.append):
            ws.deliver("book-25", PAIR, {"event": "heartbeat"})
        assert out == []


class TestOrderBookUpdates:
    async def _open(self) -> tuple[Host, MockWs, BookFeed, list[OrderBookUpdate]]:
        host, ws = _rig()
        out: list[OrderBookUpdate] = []
        feed = BookFeed()
        cm = await host.subscribe_orderbook(PAIR, out.append)
        await cm.__aenter__()
        ws.deliver("book-25", PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        return host, ws, feed, out

    async def test_ask_only_update_has_non_empty_levels(self) -> None:
        """Regression: update frames used to yield empty snapshots."""
        _, ws, feed, out = await self._open()
        ws.deliver(
            "book-25",
            PAIR,
            feed.update(asks=[["5541.30000", "3.00000000", "1534614250.100000"]]),
        )
        upd = out[1]
        assert upd.is_snapshot is False
        assert upd.asks == [(D("5541.30000"), D("3.00000000"))]
        assert upd.bids == []
        assert upd.asks or upd.bids
        assert upd.gap_before is False
        assert upd.venue_seq is None
        assert upd.trading_pair == PAIR

    async def test_bid_only_update_has_non_empty_levels(self) -> None:
        _, ws, feed, out = await self._open()
        ws.deliver(
            "book-25",
            PAIR,
            feed.update(bids=[["5541.25000", "0.70000000", "1534614251.000000"]]),
        )
        upd = out[1]
        assert upd.is_snapshot is False
        assert upd.bids == [(D("5541.25000"), D("0.70000000"))]
        assert upd.asks == []

    async def test_both_sides_five_element_frame_keeps_both_sides(self) -> None:
        _, ws, feed, out = await self._open()
        frame = feed.update(
            asks=[["5541.40000", "1.00000000", "1534614252.500000"]],
            bids=[["5541.10000", "2.00000000", "1534614252.250000"]],
        )
        assert len(frame) == 5
        ws.deliver("book-25", PAIR, frame)
        upd = out[1]
        assert upd.asks == [(D("5541.40000"), D("1.00000000"))]
        assert upd.bids == [(D("5541.10000"), D("2.00000000"))]
        assert upd.exch_ts_ns == 1534614252500000000

    async def test_zero_size_passes_through_as_delete(self) -> None:
        _, ws, feed, out = await self._open()
        ws.deliver(
            "book-25",
            PAIR,
            feed.update(asks=[["5541.30000", "0.00000000", "1534614253.000000"]]),
        )
        assert out[1].asks == [(D("5541.30000"), D("0"))]
        assert out[1].asks[0][1] == 0

    async def test_republish_fourth_element_is_a_normal_update(self) -> None:
        _, ws, feed, out = await self._open()
        ws.deliver(
            "book-25",
            PAIR,
            feed.update(asks=[["5541.80000", "0.40000000", "1534614254.000000", "r"]]),
        )
        assert out[1].asks == [(D("5541.80000"), D("0.40000000"))]
        assert out[1].is_snapshot is False

    async def test_update_exch_ts_is_max_over_both_sides(self) -> None:
        _, ws, feed, out = await self._open()
        ws.deliver(
            "book-25",
            PAIR,
            feed.update(
                asks=[
                    ["5541.30000", "3.10000000", "1534614260.000001"],
                    ["5541.80000", "0.35000000", "1534614259.999999"],
                ],
                bids=[["5541.20000", "1.60000000", "1534614260.000002"]],
            ),
        )
        assert out[1].exch_ts_ns == 1534614260000002000
        assert out[1].recv_ts_ns == FIXED_NS

    async def test_volumes_are_absolute_so_repeated_updates_keep_checksum_valid(self) -> None:
        _, ws, feed, out = await self._open()
        ws.deliver(
            "book-25", PAIR, feed.update(asks=[["5541.30000", "3.00000000", "1534614255.1"]])
        )
        ws.deliver(
            "book-25", PAIR, feed.update(asks=[["5541.30000", "1.00000000", "1534614256.2"]])
        )
        await settle()
        assert len(out) == 3
        assert out[2].asks == [(D("5541.30000"), D("1.00000000"))]
        assert out[2].gap_before is False
        assert len(ws.subscribe_frames("book")) == 1  # no resubscribe


# ---------------------------------------------------------------------------
# B. Checksum verification and resync
# ---------------------------------------------------------------------------


class TestChecksum:
    async def _open(self, depth: int = 25) -> tuple[MockWs, BookFeed, list[OrderBookUpdate]]:
        host, ws = _rig()
        out: list[OrderBookUpdate] = []
        feed = BookFeed(depth=depth)
        cm = await host.subscribe_orderbook(PAIR, out.append, depth=depth)
        await cm.__aenter__()
        ws.deliver(feed.channel, PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        return ws, feed, out

    async def test_correct_checksum_changes_nothing(self) -> None:
        ws, feed, out = await self._open()
        for vol in ("3.00000000", "4.00000000", "5.00000000"):
            ws.deliver(feed.channel, PAIR, feed.update(asks=[["5541.30000", vol, "1534614300.1"]]))
        await settle()
        assert len(out) == 4
        assert [u.gap_before for u in out] == [False] * 4
        assert len(ws.subscribe_frames("book")) == 1

    async def test_checksum_covers_top_ten_after_deleting_best_level(self) -> None:
        ws, feed, out = await self._open()
        asks = [[f"{6000 + i}.00000", "1.00000000", "1534614000.1"] for i in range(12)]
        bids = [[f"{5000 - i}.00000", "2.00000000", "1534614000.2"] for i in range(12)]
        ws.deliver(feed.channel, PAIR, feed.snapshot(asks, bids))
        # delete best ask: the former 11th level enters the checksummed top 10
        ws.deliver(
            feed.channel, PAIR, feed.update(asks=[["6000.00000", "0.00000000", "1534614001.1"]])
        )
        await settle()
        assert len(out) == 3
        assert all(isinstance(u, OrderBookUpdate) for u in out)
        assert out[2].asks == [(D("6000.00000"), D("0"))]
        assert len(ws.subscribe_frames("book")) == 1

    async def test_mismatch_drops_update_and_resubscribes(self) -> None:
        ws, feed, out = await self._open()
        bad = feed.update(asks=[["5541.30000", "3.00000000", "1534614300.1"]], bad_crc=True)
        ws.deliver(feed.channel, PAIR, bad)
        await wait_until(lambda: len(ws.subscribe_frames("book")) == 2)
        assert len(out) == 1, "the mismatching update itself must not be emitted"
        resub = ws.subscribe_frames("book")[1]
        assert resub["pair"] == [PAIR]
        assert resub["subscription"]["depth"] == 25

    async def test_updates_after_mismatch_are_dropped_until_snapshot(self) -> None:
        ws, feed, out = await self._open()
        ws.deliver(
            feed.channel,
            PAIR,
            feed.update(asks=[["5541.30000", "3.00000000", "1534614300.1"]], bad_crc=True),
        )
        await wait_until(lambda: len(ws.subscribe_frames("book")) == 2)
        for vol in ("4.00000000", "5.00000000"):
            ws.deliver(feed.channel, PAIR, feed.update(asks=[["5541.30000", vol, "1534614301.1"]]))
        await settle()
        assert len(out) == 1, "updates must be dropped while awaiting a fresh snapshot"
        assert len(ws.subscribe_frames("book")) == 2, "dropped updates must not resubscribe again"

    async def test_next_snapshot_has_gap_before_and_stream_resumes(self) -> None:
        ws, feed, out = await self._open()
        ws.deliver(
            feed.channel,
            PAIR,
            feed.update(asks=[["5541.30000", "3.00000000", "1534614300.1"]], bad_crc=True),
        )
        await wait_until(lambda: len(ws.subscribe_frames("book")) == 2)
        ws.deliver(feed.channel, PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        assert len(out) == 2
        resnap = out[1]
        assert resnap.is_snapshot is True
        assert resnap.gap_before is True
        # after the resync snapshot the stream flows again, gap flag cleared
        ws.deliver(
            feed.channel, PAIR, feed.update(bids=[["5541.20000", "9.00000000", "1534614310.1"]])
        )
        await settle()
        assert len(out) == 3
        assert out[2].is_snapshot is False
        assert out[2].gap_before is False
        assert out[2].bids == [(D("5541.20000"), D("9.00000000"))]
        assert len(ws.subscribe_frames("book")) == 2

    async def test_second_mismatch_after_resync_resubscribes_again(self) -> None:
        ws, feed, out = await self._open()
        for round_ in (2, 3):
            ws.deliver(
                feed.channel,
                PAIR,
                feed.update(asks=[["5541.30000", "3.00000000", "1534614300.1"]], bad_crc=True),
            )
            await wait_until(lambda r=round_: len(ws.subscribe_frames("book")) == r)
            ws.deliver(feed.channel, PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
        assert [u.gap_before for u in out] == [False, True, True]

    async def test_both_sides_frame_checksum_is_verified(self) -> None:
        ws, feed, out = await self._open()
        ws.deliver(
            feed.channel,
            PAIR,
            feed.update(
                asks=[["5541.40000", "1.00000000", "1534614320.1"]],
                bids=[["5541.10000", "2.00000000", "1534614320.2"]],
                bad_crc=True,
            ),
        )
        await wait_until(lambda: len(ws.subscribe_frames("book")) == 2)
        assert len(out) == 1


# ---------------------------------------------------------------------------
# C. Trades
# ---------------------------------------------------------------------------


class TestTrades:
    async def test_one_primitive_per_trade_in_batch(self) -> None:
        host, ws = _rig()
        out: list[TradeEvent] = []
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, TRADE_FRAME)
        assert len(out) == 2
        assert all(isinstance(t, TradeEvent) for t in out)
        sell, buy = out
        assert sell.side == TradeType.SELL
        assert buy.side == TradeType.BUY
        assert sell.price == D("5541.20000")
        assert sell.amount == D("0.15850568")
        assert buy.price == D("6060.00000")
        assert buy.amount == D("0.02455000")
        assert isinstance(sell.price, Decimal)
        assert isinstance(sell.amount, Decimal)
        assert sell.trading_pair == PAIR
        assert buy.trading_pair == PAIR

    async def test_timestamps(self) -> None:
        host, ws = _rig()
        out: list[TradeEvent] = []
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, TRADE_FRAME)
        assert out[0].timestamp == float("1534614057.321597")
        assert isinstance(out[0].timestamp, float)
        assert out[0].exch_ts_ns == 1534614057321597000
        assert out[1].exch_ts_ns == 1534614057324998000
        assert [t.recv_ts_ns for t in out] == [FIXED_NS, FIXED_NS]

    async def test_trade_ids_deterministic_and_unique_within_frame(self) -> None:
        host, ws = _rig()
        out: list[TradeEvent] = []
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, TRADE_FRAME)
        assert [t.exchange_trade_id for t in out] == [
            "1534614057.321597-0",
            "1534614057.324998-1",
        ]
        same_time = [
            0,
            [
                ["100.00000", "1.00000000", "1534614057.321597", "b", "l", ""],
                ["100.00000", "1.00000000", "1534614057.321597", "b", "l", ""],
            ],
            "trade",
            PAIR,
        ]
        out2: list[TradeEvent] = []
        host2, ws2 = _rig()
        async with await host2.subscribe_trades(PAIR, out2.append):
            ws2.deliver("trade", PAIR, same_time)
        ids = [t.exchange_trade_id for t in out2]
        assert ids == ["1534614057.321597-0", "1534614057.321597-1"]
        assert len(set(ids)) == 2

    async def test_recv_ts_ns_defaults_to_time_time_ns(self) -> None:
        ws = MockWs()
        host = Host(ws)
        out: list[TradeEvent] = []
        before = time.time_ns()
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, TRADE_FRAME)
        after = time.time_ns()
        assert all(t.recv_ts_ns is not None and before <= t.recv_ts_ns <= after for t in out)

    async def test_other_pair_trades_are_ignored(self) -> None:
        host, ws = _rig()
        out: list[TradeEvent] = []
        other = [0, TRADE_FRAME[1], "trade", "ETH/USD"]
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, other)
        assert out == []

    async def test_control_frames_do_not_emit(self) -> None:
        host, ws = _rig()
        out: list[Any] = []
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, {"event": "heartbeat"})
        assert out == []

    async def test_subscribe_trades_sends_trade_subscribe_frame(self) -> None:
        host, ws = _rig()
        async with await host.subscribe_trades(PAIR, lambda t: None):
            pass
        assert len(ws.subscribe_frames("trade")) == 1


# ---------------------------------------------------------------------------
# D. Raw API stays available with the previous signatures / callback types
# ---------------------------------------------------------------------------


class TestRawApi:
    async def test_orderbook_raw_emits_book_snapshot_schema(self) -> None:
        from market_connector.exchanges.kraken.schemas.ws import BookSnapshot

        host, ws = _rig()
        out: list[BookSnapshot] = []
        async with await host.subscribe_orderbook_raw(PAIR, out.append, depth=25):
            ws.deliver("book-25", PAIR, BookFeed().snapshot(SNAP_ASKS, SNAP_BIDS))
        assert len(out) == 1
        assert isinstance(out[0], BookSnapshot)
        assert out[0].asks[0].price == "5541.30000"

    async def test_orderbook_raw_sends_subscribe_message(self) -> None:
        host, ws = _rig()
        async with await host.subscribe_orderbook_raw(PAIR, lambda s: None, depth=10):
            pass
        frame = ws.sent_frames()[0]
        assert frame["event"] == "subscribe"
        assert frame["subscription"] == {"name": "book", "depth": 10}
        assert ws.sent_frames()[1]["event"] == "unsubscribe"

    async def test_trades_raw_emits_raw_trade_event_schema(self) -> None:
        from market_connector.exchanges.kraken.schemas.ws import TradeEvent as RawTradeEvent

        host, ws = _rig()
        out: list[RawTradeEvent] = []
        async with await host.subscribe_trades_raw(PAIR, out.append):
            ws.deliver("trade", PAIR, TRADE_FRAME)
        assert len(out) == 1
        assert isinstance(out[0], RawTradeEvent)
        assert len(out[0].trades) == 2
        assert out[0].trades[0].side == "s"

    async def test_trades_raw_sends_subscribe_message(self) -> None:
        host, ws = _rig()
        async with await host.subscribe_trades_raw(PAIR, lambda e: None):
            pass
        assert ws.sent_frames()[0]["subscription"] == {"name": "trade"}


# ---------------------------------------------------------------------------
# E. Conformance via the shared contract
# ---------------------------------------------------------------------------


class TestKrakenMarketDataConformance(MarketDataSubscriptionContract):
    @pytest.fixture
    def trading_pair(self) -> str:
        return PAIR

    @pytest.fixture
    async def orderbook_updates(self) -> list[Any]:
        host, ws = _rig()
        out: list[Any] = []
        feed = BookFeed()
        async with await host.subscribe_orderbook(PAIR, out.append):
            ws.deliver(feed.channel, PAIR, feed.snapshot(SNAP_ASKS, SNAP_BIDS))
            ws.deliver(
                feed.channel,
                PAIR,
                feed.update(asks=[["5541.30000", "3.00000000", "1534614250.1"]]),
            )
            ws.deliver(
                feed.channel,
                PAIR,
                feed.update(
                    asks=[["5541.40000", "1.00000000", "1534614252.5"]],
                    bids=[["5541.10000", "0.00000000", "1534614252.2"]],
                ),
            )
        return out

    @pytest.fixture
    async def trade_events(self) -> list[Any]:
        host, ws = _rig()
        out: list[Any] = []
        async with await host.subscribe_trades(PAIR, out.append):
            ws.deliver("trade", PAIR, TRADE_FRAME)
        return out

    def test_fixture_drives_snapshot_then_updates(self, orderbook_updates: list[Any]) -> None:
        assert [u.is_snapshot for u in orderbook_updates] == [True, False, False]
        assert all(u.asks or u.bids for u in orderbook_updates)


class TestNotReady:
    async def test_orderbook_not_ready_raises(self) -> None:
        class _Down(Host):
            @property
            def ready(self) -> bool:
                return False

        with pytest.raises(GatewayNotStartedError):
            await _Down(MockWs()).subscribe_orderbook(PAIR, lambda u: None)

    async def test_trades_not_ready_raises(self) -> None:
        class _Down(Host):
            @property
            def ready(self) -> bool:
                return False

        with pytest.raises(GatewayNotStartedError):
            await _Down(MockWs()).subscribe_trades(PAIR, lambda t: None)
