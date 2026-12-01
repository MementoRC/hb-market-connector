"""Acceptance tests (#368, PR 3): Coinbase streams conform to MarketDataGateway.

Every behavioural test pushes RAW JSON text frames through the fake market socket of a real,
started ``CoinbaseGateway``: ``WsConnectorBase._listen_loop`` -> ``json.loads`` -> decoder ->
``_route_message`` -> routing table -> handler. Only the socket is faked, so a dead live path
(wrong routing key, payload shape) fails here, not only in production.

Pinned decisions:

* Wire in: Coinbase Advanced Trade envelopes
  ``{"channel", "client_id", "timestamp", "sequence_num", "events"}`` with envelope channels
  ``l2_data`` (book) and ``market_trades``. Subscribed with ``subscribe_orderbook`` /
  ``subscribe_trades`` on the pair ``"BTC-USD"``.
* Wire out: entering a subscription sends ``{"type": "subscribe", "product_ids": [pair],
  "channel": "level2" | "market_trades"}`` on the market socket.
* Book: ``OrderBookUpdate`` per ``l2_data`` event of the subscribed product (other products
  ignored); ``is_snapshot`` from ``event.type``; absolute sizes, 0 passes through as a delete.
* ``venue_seq`` = envelope ``sequence_num``; ``exch_ts_ns`` = envelope ``timestamp`` as exact
  integer nanoseconds (RFC3339, any fraction length, no float rounding).
* Gap: ``sequence_num`` is per connection across ALL frames (heartbeats, acks, other products).
  A frame whose number is not ``last + 1`` is a gap; the first book update emitted at or after
  it carries ``gap_before=True`` (and is still emitted); later contiguous updates are False.
  The first frame on a connection seeds the count and is never a gap.
* Trades: one ``TradeEvent`` per trade of the subscribed product; ``side`` BUY/SELL;
  ``exch_ts_ns`` = the trade's own ``time`` in exact ns; ``timestamp`` stays float seconds.
* Clock: ``gateway._now_ns`` (``() -> int``) feeds ``recv_ts_ns``; default ``time.time_ns``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from market_connector.exchanges.coinbase.coinbase_gateway import CoinbaseGateway
from market_connector.exchanges.coinbase.config import CoinbaseConfig
from market_connector.primitives import OrderBookUpdate, TradeEvent, TradeType
from market_connector.testing.contract import MarketDataSubscriptionContract
from market_connector.transport.response import Response

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_CONNECT_TARGET = "market_connector.transport.ws_base.websockets.connect"
PAIR = "BTC-USD"
OTHER = "ETH-USD"
FIXED_NS = 1_700_000_000_123_456_789
D = Decimal
DECOY = "2026-11-28T16:00:00.000000001Z"  # per-update event_time: must NOT win over the envelope


def _ns(iso_seconds: str, frac_digits: str = "") -> int:
    """Epoch ns of an ISO 'YYYY-MM-DDTHH:MM:SS' (UTC) plus a decimal fraction digit string."""
    sec = int(datetime.fromisoformat(iso_seconds).replace(tzinfo=UTC).timestamp())
    return sec * 10**9 + int(frac_digits.ljust(9, "0")) if frac_digits else sec * 10**9


TS = "2026-11-28T16:28:10.123456789Z"
TS_NS = _ns("2026-11-28T16:28:10", "123456789")


async def until(predicate: Callable[[], bool], timeout: float = 1.5) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout)


class FakeWs:
    def __init__(self, url: str) -> None:
        self.url = url
        self.sent: list[str] = []
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()

    def push_text(self, frame: dict[str, Any]) -> None:
        self._queue.put_nowait(json.dumps(frame))

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        return None

    async def ping(self) -> None:
        return None

    def __aiter__(self) -> FakeWs:
        return self

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def subscribe_frames(self, channel: str) -> list[dict[str, Any]]:
        parsed = [json.loads(s) for s in self.sent]
        return [f for f in parsed if f.get("type") == "subscribe" and f.get("channel") == channel]


class Rig:
    def __init__(self, gateway: CoinbaseGateway) -> None:
        self.gw = gateway
        self.sockets: dict[str, list[FakeWs]] = defaultdict(list)

    def connect(self, url: str, *_: Any, **__: Any) -> FakeWs:
        ws = FakeWs(url)
        self.sockets[url].append(ws)
        return ws

    @property
    def market(self) -> FakeWs:
        return self.sockets[self.gw._config.ws_url][0]

    def push(self, frame: dict[str, Any]) -> None:
        self.market.push_text(frame)


@pytest.fixture(scope="module")
def private_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
async def rig(private_pem: str) -> AsyncIterator[Rig]:
    gateway = CoinbaseGateway(
        CoinbaseConfig(api_key="organizations/org-1/apiKeys/key-1", secret_key=private_pem)
    )
    gateway._now_ns = lambda: FIXED_NS  # type: ignore[attr-defined]
    the_rig = Rig(gateway)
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


# ---------------------------------------------------------------------------
# Frame builders (raw Coinbase Advanced Trade wire shapes)
# ---------------------------------------------------------------------------


def envelope(seq: int, channel: str, events: list[dict[str, Any]], ts: str = TS) -> dict[str, Any]:
    return {
        "channel": channel,
        "client_id": "",
        "timestamp": ts,
        "sequence_num": seq,
        "events": events,
    }


def l2_event(kind: str, updates: list[tuple[str, str, str]], product: str = PAIR) -> dict[str, Any]:
    return {
        "type": kind,
        "product_id": product,
        "updates": [
            {"side": s, "event_time": DECOY, "price_level": p, "new_quantity": q}
            for s, p, q in updates
        ],
    }


def l2(
    seq: int,
    kind: str,
    updates: list[tuple[str, str, str]],
    *,
    ts: str = TS,
    product: str = PAIR,
) -> dict[str, Any]:
    return envelope(seq, "l2_data", [l2_event(kind, updates, product)], ts)


def heartbeat(seq: int) -> dict[str, Any]:
    return envelope(seq, "heartbeats", [{"current_time": "t", "heartbeat_counter": "1"}])


def trade(
    tid: str, side: str, price: str, size: str, time_: str, product: str = PAIR
) -> dict[str, Any]:
    return {
        "trade_id": tid,
        "product_id": product,
        "price": price,
        "size": size,
        "side": side,
        "time": time_,
    }


def trades_frame(seq: int, trades: list[dict[str, Any]], ts: str = TS) -> dict[str, Any]:
    return envelope(seq, "market_trades", [{"type": "update", "trades": trades}], ts)


SNAP = [
    ("bid", "50000.00", "1.5"),
    ("bid", "49999.50", "0.25"),
    ("offer", "50001.00", "2"),
    ("offer", "50002.50", "0.75"),
]


# ---------------------------------------------------------------------------
# A. Order book through the live path
# ---------------------------------------------------------------------------


class TestOrderBookLive:
    async def test_snapshot_event_maps_to_snapshot_update(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1)
        snap = out[0]
        assert isinstance(snap, OrderBookUpdate)
        assert snap.is_snapshot is True
        assert snap.gap_before is False
        assert snap.trading_pair == PAIR
        assert snap.bids == [(D("50000.00"), D("1.5")), (D("49999.50"), D("0.25"))]
        assert snap.asks == [(D("50001.00"), D("2")), (D("50002.50"), D("0.75"))]

    async def test_update_event_is_delta_with_absolute_sizes_and_zero_delete(
        self, rig: Rig
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(2, "update", [("bid", "50000.00", "0"), ("offer", "50001.00", "3.25")]))
            await until(lambda: len(out) >= 2)
        upd = out[1]
        assert upd.is_snapshot is False
        assert upd.bids == [(D("50000.00"), D("0"))]
        assert upd.asks == [(D("50001.00"), D("3.25"))]

    async def test_venue_seq_is_envelope_sequence_num(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(41, "snapshot", SNAP))
            rig.push(l2(42, "update", [("bid", "50000.00", "2")]))
            await until(lambda: len(out) >= 2)
        assert [u.venue_seq for u in out] == [41, 42]

    async def test_exch_ts_ns_is_envelope_timestamp_exact(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP, ts="2026-11-28T16:28:10.123456789Z"))
            await until(lambda: len(out) >= 1)
        assert out[0].exch_ts_ns == 1_795_883_290_123_456_789
        assert out[0].exch_ts_ns == TS_NS

    @pytest.mark.parametrize(
        ("ts", "expected"),
        [
            ("2026-11-28T16:28:10.999999999Z", _ns("2026-11-28T16:28:10", "999999999")),
            ("2026-11-28T16:28:10.000000001Z", _ns("2026-11-28T16:28:10", "000000001")),
            ("2026-11-28T16:28:10.123456Z", _ns("2026-11-28T16:28:10", "123456")),
            ("2026-11-28T16:28:10.5Z", _ns("2026-11-28T16:28:10", "5")),
            ("2026-11-28T16:28:10Z", _ns("2026-11-28T16:28:10")),
        ],
    )
    async def test_exch_ts_ns_exact_for_any_fraction_length(
        self, rig: Rig, ts: str, expected: int
    ) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP, ts=ts))
            await until(lambda: len(out) >= 1)
        assert out[0].exch_ts_ns == expected

    async def test_recv_ts_ns_comes_from_injected_clock(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1)
        assert out[0].recv_ts_ns == FIXED_NS

    async def test_recv_ts_ns_defaults_to_time_time_ns(self, rig: Rig) -> None:
        del rig.gw._now_ns  # type: ignore[attr-defined]  # fall back to the class default
        out: list[OrderBookUpdate] = []
        before = time.time_ns()
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1)
        after = time.time_ns()
        assert out[0].recv_ts_ns is not None
        assert before <= out[0].recv_ts_ns <= after

    async def test_other_product_events_are_ignored(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(
                envelope(
                    1,
                    "l2_data",
                    [
                        l2_event("snapshot", [("bid", "3000", "1")], OTHER),
                        l2_event("snapshot", SNAP),
                    ],
                )
            )
            await until(lambda: len(out) >= 1)
            await asyncio.sleep(0.05)
        assert len(out) == 1
        assert out[0].trading_pair == PAIR
        assert D("3000") not in {p for p, _ in out[0].bids}

    async def test_leaving_context_stops_delivery(self, rig: Rig) -> None:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            await until(lambda: len(out) >= 1)
        rig.push(l2(2, "update", [("bid", "50000.00", "9")]))
        await asyncio.sleep(0.1)
        assert len(out) == 1

    async def test_subscribe_sends_level2_frame_on_market_socket(self, rig: Rig) -> None:
        async with await rig.gw.subscribe_orderbook(PAIR, lambda u: None):
            await until(lambda: bool(rig.market.subscribe_frames("level2")))
        frame = rig.market.subscribe_frames("level2")[0]
        assert frame["product_ids"] == [PAIR]


# ---------------------------------------------------------------------------
# B. Sequence gaps (per connection, across all frames)
# ---------------------------------------------------------------------------


class TestSequenceGap:
    async def _book(
        self, rig: Rig, frames: list[dict[str, Any]], expect: int
    ) -> list[OrderBookUpdate]:
        out: list[OrderBookUpdate] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            for frame in frames:
                rig.push(frame)
            await until(lambda: len(out) >= expect)
            await asyncio.sleep(0.05)
        return out

    async def test_contiguous_sequence_has_no_gap(self, rig: Rig) -> None:
        out = await self._book(
            rig,
            [
                l2(1, "snapshot", SNAP),
                l2(2, "update", [("bid", "50000.00", "2")]),
                l2(3, "update", [("bid", "50000.00", "3")]),
            ],
            3,
        )
        assert [u.gap_before for u in out] == [False, False, False]

    async def test_skipped_number_drops_updates_until_the_flagged_resync_snapshot(
        self, rig: Rig
    ) -> None:
        # superseded by #373: in-session gap triggers resync
        out = await self._book(
            rig,
            [
                l2(1, "snapshot", SNAP),
                l2(2, "update", [("bid", "50000.00", "2")]),
                l2(4, "update", [("offer", "50001.00", "7")]),  # gap: dropped
                l2(5, "snapshot", SNAP),
                l2(6, "update", [("offer", "50001.00", "8")]),
            ],
            4,
        )
        assert [u.venue_seq for u in out] == [1, 2, 5, 6]
        assert [u.gap_before for u in out] == [False, False, True, False]
        assert out[2].is_snapshot is True

    async def test_repeated_or_backward_number_is_a_gap(self, rig: Rig) -> None:
        # superseded by #373: in-session gap triggers resync
        out = await self._book(
            rig,
            [
                l2(5, "snapshot", SNAP),
                l2(6, "update", [("bid", "50000.00", "2")]),
                l2(6, "update", [("bid", "50000.00", "3")]),  # repeated: gap, dropped
                l2(7, "snapshot", SNAP),
            ],
            3,
        )
        assert [u.gap_before for u in out] == [False, False, True]
        assert out[2].is_snapshot is True

    async def test_first_frame_seeds_the_count_whatever_its_number(self, rig: Rig) -> None:
        out = await self._book(rig, [l2(5000, "snapshot", SNAP)], 1)
        assert out[0].gap_before is False
        assert out[0].venue_seq == 5000

    async def test_heartbeat_consuming_a_number_is_not_a_gap(self, rig: Rig) -> None:
        out = await self._book(
            rig,
            [
                l2(1, "snapshot", SNAP),
                heartbeat(2),
                l2(3, "update", [("bid", "50000.00", "2")]),
            ],
            2,
        )
        assert [u.gap_before for u in out] == [False, False]

    async def test_other_product_frame_consuming_a_number_is_not_a_gap(self, rig: Rig) -> None:
        out = await self._book(
            rig,
            [
                l2(1, "snapshot", SNAP),
                l2(2, "snapshot", [("bid", "3000", "1")], product=OTHER),
                l2(3, "update", [("bid", "50000.00", "2")]),
            ],
            2,
        )
        assert [u.gap_before for u in out] == [False, False]

    async def test_gap_seen_on_a_non_book_frame_flags_the_resync_snapshot(self, rig: Rig) -> None:
        # superseded by #373: in-session gap triggers resync
        out = await self._book(
            rig,
            [
                l2(1, "snapshot", SNAP),
                heartbeat(3),  # 2 was lost
                l2(4, "update", [("bid", "50000.00", "2")]),  # dropped: resync pending
                l2(5, "snapshot", SNAP),
                l2(6, "update", [("bid", "50000.00", "3")]),
            ],
            3,
        )
        assert [u.gap_before for u in out] == [False, True, False]
        assert out[1].is_snapshot is True


# ---------------------------------------------------------------------------
# C. Trades through the live path
# ---------------------------------------------------------------------------

T1 = "2026-11-28T16:28:10.123456789Z"
T2 = "2026-11-28T16:28:10.999999999Z"


class TestTradesLive:
    async def test_one_trade_event_per_trade_with_side_and_decimals(self, rig: Rig) -> None:
        out: list[TradeEvent] = []
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(
                trades_frame(
                    1,
                    [
                        trade("t-1", "BUY", "50000.10", "0.015", T1),
                        trade("t-2", "SELL", "49999.90", "2", T2),
                    ],
                )
            )
            await until(lambda: len(out) >= 2)
        assert len(out) == 2
        buy, sell = out
        assert isinstance(buy, TradeEvent)
        assert (buy.exchange_trade_id, buy.side) == ("t-1", TradeType.BUY)
        assert (sell.exchange_trade_id, sell.side) == ("t-2", TradeType.SELL)
        assert (buy.price, buy.amount) == (D("50000.10"), D("0.015"))
        assert (sell.price, sell.amount) == (D("49999.90"), D("2"))
        assert buy.trading_pair == sell.trading_pair == PAIR

    async def test_exch_ts_ns_is_trade_time_exact_and_timestamp_stays_float(self, rig: Rig) -> None:
        out: list[TradeEvent] = []
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(
                trades_frame(
                    1,
                    [
                        trade("t-1", "BUY", "1", "1", T1),
                        trade("t-2", "SELL", "1", "1", T2),
                    ],
                    ts="2026-11-28T16:28:11.000000000Z",  # envelope time must NOT be used
                )
            )
            await until(lambda: len(out) >= 2)
        assert out[0].exch_ts_ns == _ns("2026-11-28T16:28:10", "123456789")
        assert out[1].exch_ts_ns == _ns("2026-11-28T16:28:10", "999999999")
        assert isinstance(out[0].timestamp, float)
        assert out[0].timestamp == pytest.approx(TS_NS / 1e9)

    async def test_recv_ts_ns_comes_from_injected_clock(self, rig: Rig) -> None:
        out: list[TradeEvent] = []
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(trades_frame(1, [trade("t-1", "BUY", "1", "1", T1)]))
            await until(lambda: len(out) >= 1)
        assert out[0].recv_ts_ns == FIXED_NS

    async def test_recv_ts_ns_defaults_to_time_time_ns(self, rig: Rig) -> None:
        del rig.gw._now_ns  # type: ignore[attr-defined]
        out: list[TradeEvent] = []
        before = time.time_ns()
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(trades_frame(1, [trade("t-1", "BUY", "1", "1", T1)]))
            await until(lambda: len(out) >= 1)
        after = time.time_ns()
        assert out[0].recv_ts_ns is not None
        assert before <= out[0].recv_ts_ns <= after

    async def test_other_product_trades_are_ignored(self, rig: Rig) -> None:
        out: list[TradeEvent] = []
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(
                trades_frame(
                    1,
                    [
                        trade("x-1", "BUY", "3000", "1", T1, product=OTHER),
                        trade("t-1", "SELL", "50000", "1", T1),
                    ],
                )
            )
            await until(lambda: len(out) >= 1)
            await asyncio.sleep(0.05)
        assert [t.exchange_trade_id for t in out] == ["t-1"]

    async def test_subscribe_sends_market_trades_frame_on_market_socket(self, rig: Rig) -> None:
        async with await rig.gw.subscribe_trades(PAIR, lambda t: None):
            await until(lambda: bool(rig.market.subscribe_frames("market_trades")))
        assert rig.market.subscribe_frames("market_trades")[0]["product_ids"] == [PAIR]


# ---------------------------------------------------------------------------
# D. Conformance via the shared contract (fixtures driven through the live path)
# ---------------------------------------------------------------------------


class TestCoinbaseMarketDataConformance(MarketDataSubscriptionContract):
    @pytest.fixture
    def trading_pair(self) -> str:
        return PAIR

    @pytest.fixture
    async def orderbook_updates(self, rig: Rig) -> list[Any]:
        out: list[Any] = []
        async with await rig.gw.subscribe_orderbook(PAIR, out.append):
            rig.push(l2(1, "snapshot", SNAP))
            rig.push(l2(2, "update", [("bid", "50000.00", "0"), ("offer", "50001.00", "3")]))
            with contextlib.suppress(TimeoutError):  # the contract tests report "no updates"
                await until(lambda: len(out) >= 2)
        return out

    @pytest.fixture
    async def trade_events(self, rig: Rig) -> list[Any]:
        out: list[Any] = []
        async with await rig.gw.subscribe_trades(PAIR, out.append):
            rig.push(
                trades_frame(
                    1,
                    [trade("t-1", "BUY", "50000", "1", T1), trade("t-2", "SELL", "50000", "1", T2)],
                )
            )
            with contextlib.suppress(TimeoutError):
                await until(lambda: len(out) >= 2)
        return out
