"""SubscriptionsMixin: WebSocket channel subscriptions via Kraken WS API v1."""

from __future__ import annotations

import asyncio
import contextlib
import time
import zlib
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from market_connector.exceptions import GatewayNotStartedError
from market_connector.exchanges.kraken.ack_gate import gated_subscribe
from market_connector.exchanges.kraken.schemas.ws import (
    BookSnapshot,
    OpenOrdersEvent,
    OwnTradesEvent,
)
from market_connector.exchanges.kraken.schemas.ws import TradeEvent as RawTradeEvent
from market_connector.exchanges.kraken.specs import KRAKEN_WS_DECODER
from market_connector.primitives import OrderBookUpdate, TradeEvent, TradeType
from market_connector.ws_models.decoder import WsMessageKind

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from market_connector.exchanges.kraken.mixins.protocols import HasReady, HasWs

_CHECKSUM_DEPTH = 10
_SIDE_MAP = {"b": TradeType.BUY, "s": TradeType.SELL}


def _ts_to_ns(text: str) -> int:
    """Exact seconds-string to integer nanoseconds (no float rounding)."""
    return int(Decimal(text).scaleb(9))


def _to_trade_event(pair: str, entry: list[str], index: int, recv_ts_ns: int) -> TradeEvent:
    price, volume, time_str, side = entry[0], entry[1], entry[2], entry[3]
    return TradeEvent(
        exchange_trade_id=f"{time_str}-{index}",
        trading_pair=pair,
        price=Decimal(price),
        amount=Decimal(volume),
        side=_SIDE_MAP[side],
        timestamp=float(time_str),
        recv_ts_ns=recv_ts_ns,
        exch_ts_ns=_ts_to_ns(time_str),
    )


def _clean(text: str) -> str:
    return text.replace(".", "").lstrip("0")


class _BookStream:
    """Maintains one pair's book, verifies Kraken's CRC32, and emits OrderBookUpdates."""

    def __init__(
        self,
        pair: str,
        depth: int,
        now_ns: Callable[[], int],
        callback: Callable[[OrderBookUpdate], None],
        resubscribe: Callable[[], None],
    ) -> None:
        self._pair = pair
        self._depth = depth
        self._now_ns = now_ns
        self._callback = callback
        self._resubscribe = resubscribe
        # price -> (price_str, size_str), raw strings kept for the checksum
        self._asks: dict[Decimal, tuple[str, str]] = {}
        self._bids: dict[Decimal, tuple[str, str]] = {}
        self._synced = False
        self._gap_pending = False
        self._counter = 0

    def on_frame(self, raw: Any) -> None:
        if not isinstance(raw, list) or len(raw) < 4:
            return
        parts = [p for p in raw[1:-2] if isinstance(p, dict)]
        merged: dict[str, Any] = {}
        for part in parts:
            merged.update(part)
        if "as" in merged or "bs" in merged:
            self._on_snapshot(merged)
        elif self._synced:
            self._on_update(merged)

    def _emit(
        self,
        asks: list[list[str]],
        bids: list[list[str]],
        *,
        is_snapshot: bool,
        gap_before: bool,
    ) -> None:
        stamps = [_ts_to_ns(lv[2]) for lv in (*asks, *bids)]
        self._counter += 1
        self._callback(
            OrderBookUpdate(
                trading_pair=self._pair,
                asks=[(Decimal(lv[0]), Decimal(lv[1])) for lv in asks],
                bids=[(Decimal(lv[0]), Decimal(lv[1])) for lv in bids],
                update_id=self._counter,
                recv_ts_ns=self._now_ns(),
                exch_ts_ns=max(stamps) if stamps else None,
                venue_seq=None,
                is_snapshot=is_snapshot,
                gap_before=gap_before,
            )
        )

    def _on_snapshot(self, payload: dict[str, Any]) -> None:
        asks, bids = payload.get("as", []), payload.get("bs", [])
        self._asks = {Decimal(lv[0]): (lv[0], lv[1]) for lv in asks}
        self._bids = {Decimal(lv[0]): (lv[0], lv[1]) for lv in bids}
        gap = self._gap_pending
        self._gap_pending = False
        self._synced = True
        self._emit(asks, bids, is_snapshot=True, gap_before=gap)

    def _apply(
        self, book: dict[Decimal, tuple[str, str]], levels: list[list[str]], *, asks: bool
    ) -> None:
        for lv in levels:
            if Decimal(lv[1]) == 0:
                book.pop(Decimal(lv[0]), None)
            else:
                book[Decimal(lv[0])] = (lv[0], lv[1])
        for price in sorted(book, reverse=not asks)[self._depth :]:
            del book[price]

    def _checksum(self) -> int:
        top_asks = [self._asks[p] for p in sorted(self._asks)[:_CHECKSUM_DEPTH]]
        top_bids = [self._bids[p] for p in sorted(self._bids, reverse=True)[:_CHECKSUM_DEPTH]]
        text = "".join(_clean(p) + _clean(s) for p, s in (*top_asks, *top_bids))
        return zlib.crc32(text.encode())

    def _on_update(self, payload: dict[str, Any]) -> None:
        asks, bids = payload.get("a", []), payload.get("b", [])
        self._apply(self._asks, asks, asks=True)
        self._apply(self._bids, bids, asks=False)
        expected = payload.get("c")
        if expected is not None and int(expected) != self._checksum():
            self._synced = False
            self._gap_pending = True
            self._resubscribe()
            return
        self._emit(asks, bids, is_snapshot=False, gap_before=False)


@asynccontextmanager
async def _trade_ctx(
    ws: Any, trading_pair: str, handler: Callable[[Any], None]
) -> AsyncGenerator[None, None]:
    """Subscribe to the public ``trade`` channel; unsubscribe on exit is best-effort."""
    frame = {"event": "subscribe", "pair": [trading_pair], "subscription": {"name": "trade"}}
    await _register_route(ws, "trade", trading_pair, handler, frame)
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            await ws.send({**frame, "event": "unsubscribe"})
        ws.unsubscribe("trade", trading_pair)


async def _register_route(
    ws: Any,
    channel: str,
    pair: str | None,
    handler: Callable[[Any], None],
    message: dict[str, Any],
) -> None:
    """Register the route and send the subscribe frame; drop the route if the send fails."""
    ws.subscribe(channel, pair, handler)
    try:
        await ws.send(message)
    except BaseException:
        ws.unsubscribe(channel, pair)
        raise


@asynccontextmanager
async def _private_ctx(
    host: Any, channel: str, handler: Callable[[Any], None]
) -> AsyncGenerator[None, None]:
    """Ack-gated subscribe on the private connector; unsubscribe on exit is best-effort."""
    ws = host._ws_private
    gate = getattr(host, "_ack_gate", None)
    if gate is None:
        raise RuntimeError("private subscribes need the host's _ack_gate (an AckGate); none set")
    await gated_subscribe(
        ws,
        gate,
        lambda: host._config.subscribe_ack_timeout,
        channel,
        handler,
        {"event": "subscribe", "subscription": {"name": channel}},
    )
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            await ws.send({"event": "unsubscribe", "subscription": {"name": channel}})
        ws.unsubscribe(channel, None)


class SubscriptionsMixin:
    """Mixin providing WebSocket channel subscription helpers for Kraken.

    Public channels (book, trade) use PassThroughAuth — no token needed.
    Private channels (ownTrades, openOrders) use TokenFetchAuth — the token
    is injected automatically by the auth model at send time.

    Each ``subscribe_*`` method returns an async context manager.  Entering it
    registers the handler and sends the subscribe wire message; exiting removes
    the handler and sends an unsubscribe message (best-effort).

    Handlers receive the raw frame so that schemas such as
    :class:`~..schemas.ws.OwnTradesEvent` can reconstruct from the full array
    (Kraken v1 WS quirk: private-channel payload at index 1 is the channel
    name string, not the data).

    Example::

        async with await connector.subscribe_orderbook("XBT/USD", on_book):
            await asyncio.sleep(60)
    """

    _now_ns: Callable[[], int] = staticmethod(time.time_ns)

    async def subscribe_orderbook(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        trading_pair: str,
        callback: Callable[[OrderBookUpdate], None],
        depth: int = 25,
    ) -> Any:
        """Subscribe to the book channel, emitting checksum-verified ``OrderBookUpdate``s.

        Snapshots emit ``is_snapshot=True``; updates carry absolute sizes (0 deletes).
        On a CRC32 mismatch the update is dropped, updates are ignored until the next
        snapshot, one resubscribe is sent, and that snapshot has ``gap_before=True``.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        channel = f"book-{depth}"
        ws = self._ws
        sub_frame = {
            "event": "subscribe",
            "pair": [trading_pair],
            "subscription": {"name": "book", "depth": depth},
        }
        tasks: set[asyncio.Task[None]] = set()

        async def _resubscribe() -> None:
            with contextlib.suppress(Exception):
                await ws.send({**sub_frame, "event": "unsubscribe"})
            await ws.send(sub_frame)

        def _request_resubscribe() -> None:
            task = asyncio.get_running_loop().create_task(_resubscribe())
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        stream = _BookStream(trading_pair, depth, self._now_ns, callback, _request_resubscribe)

        # A class (not a generator) so the route survives if the caller drops the manager
        # object after __aenter__: generator finalisation would otherwise unsubscribe it.
        class _Ctx:
            async def __aenter__(self) -> None:
                await _register_route(ws, channel, trading_pair, stream.on_frame, sub_frame)

            async def __aexit__(self, *_exc: object) -> None:
                with contextlib.suppress(Exception):
                    await ws.send({**sub_frame, "event": "unsubscribe"})
                ws.unsubscribe(channel, trading_pair)
                for task in tasks:
                    task.cancel()

        return _Ctx()

    async def subscribe_trades(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        trading_pair: str,
        callback: Callable[[TradeEvent], None],
    ) -> Any:
        """Subscribe to the ``trade`` channel, emitting one ``TradeEvent`` per trade.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        now_ns = self._now_ns

        def _handler(raw: Any) -> None:
            if not isinstance(raw, list) or raw[-1] != trading_pair:
                return
            recv = now_ns()
            for index, entry in enumerate(raw[1]):
                callback(_to_trade_event(trading_pair, entry, index, recv))

        return _trade_ctx(self._ws, trading_pair, _handler)

    async def subscribe_orderbook_raw(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        trading_pair: str,
        callback: Callable[[BookSnapshot], None],
        depth: int = 25,
    ) -> Any:
        """Subscribe to the ``book-<depth>`` channel for *trading_pair*.

        Args:
            trading_pair: Kraken WS pair name (e.g. ``"XBT/USD"``).
            callback: Invoked with a :class:`~..schemas.ws.BookSnapshot` on
                each snapshot frame.
            depth: Order-book depth requested (default ``25``).

        Returns:
            Async context manager; yields ``None``.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        channel = f"book-{depth}"

        def _handler(raw: Any) -> None:
            normalized = KRAKEN_WS_DECODER.decode(raw)
            if normalized.kind != WsMessageKind.DATA:
                return
            # Kraken book-snapshot payload is always a dict; guard the list arm
            # for mypy (NormalizedWsMessage.payload is typed as dict | list).
            if not isinstance(normalized.payload, dict):
                return
            callback(BookSnapshot.from_payload(normalized.payload))

        @asynccontextmanager
        async def _ctx() -> AsyncGenerator[None, None]:
            await _register_route(
                self._ws,
                channel,
                trading_pair,
                _handler,
                {
                    "event": "subscribe",
                    "pair": [trading_pair],
                    "subscription": {"name": "book", "depth": depth},
                },
            )
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    await self._ws.send(
                        {
                            "event": "unsubscribe",
                            "pair": [trading_pair],
                            "subscription": {"name": "book", "depth": depth},
                        }
                    )
                self._ws.unsubscribe(channel, trading_pair)

        return _ctx()

    async def subscribe_trades_raw(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        trading_pair: str,
        callback: Callable[[RawTradeEvent], None],
    ) -> Any:
        """Subscribe to the ``trade`` channel, emitting raw Kraken ``TradeEvent`` schemas.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        def _handler(raw: Any) -> None:
            normalized = KRAKEN_WS_DECODER.decode(raw)
            if normalized.kind != WsMessageKind.DATA:
                return
            callback(RawTradeEvent.from_frame(raw))

        return _trade_ctx(self._ws, trading_pair, _handler)

    async def subscribe_own_trades(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        callback: Callable[[OwnTradesEvent], None],
    ) -> Any:
        """Subscribe to the private ``ownTrades`` channel.

        The WS token is injected by ``TokenFetchAuth`` at send time.

        Kraken v1 WS quirk: the ownTrades frame is
        ``[trades_list, "ownTrades", {"sequence": N}]``.
        The raw frame is passed to :meth:`~..schemas.ws.OwnTradesEvent.from_raw_frame`
        which reconstructs the full event from the array.

        Args:
            callback: Invoked with an :class:`~..schemas.ws.OwnTradesEvent`
                for each ownTrades frame.

        Returns:
            Async context manager; yields ``None``.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        channel = "ownTrades"

        def _handler(raw: Any) -> None:
            normalized = KRAKEN_WS_DECODER.decode(raw)
            if normalized.kind != WsMessageKind.DATA:
                return
            callback(OwnTradesEvent.from_raw_frame(raw))

        return _private_ctx(self, channel, _handler)

    async def subscribe_open_orders(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        callback: Callable[[OpenOrdersEvent], None],
    ) -> Any:
        """Subscribe to the private ``openOrders`` channel.

        The WS token is injected by ``TokenFetchAuth`` at send time.

        Kraken v1 WS quirk: the openOrders frame is
        ``[orders_list, "openOrders", {"sequence": N}]``.
        The raw frame is passed to :meth:`~..schemas.ws.OpenOrdersEvent.from_raw_frame`
        which reconstructs the full event from the array.

        Args:
            callback: Invoked with an :class:`~..schemas.ws.OpenOrdersEvent`
                for each openOrders frame.

        Returns:
            Async context manager; yields ``None``.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        channel = "openOrders"

        def _handler(raw: Any) -> None:
            normalized = KRAKEN_WS_DECODER.decode(raw)
            if normalized.kind != WsMessageKind.DATA:
                return
            callback(OpenOrdersEvent.from_raw_frame(raw))

        return _private_ctx(self, channel, _handler)
