"""SubscriptionsMixin: WebSocket orderbook and trade subscriptions via Coinbase WS API.

Conforms to ``MarketDataSubscriptionContract`` (#368). Frames are decoded by
:class:`~market_connector.exchanges.coinbase.market_stream.CoinbaseMarketDecoder` and routed
by envelope channel (``l2_data`` / ``market_trades``, pair ``None``); one routing entry per
channel fans out to every subscribed product. Entering a context sends the wire subscribe
frame; leaving it sends the unsubscribe (best-effort) and drops the handler.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from market_connector.exceptions import GatewayNotStartedError, SubscriptionRejectedError
from market_connector.exchanges.coinbase.converters import (
    rfc3339_to_ns,
    to_exchange_pair,
    to_orderbook_update,
    to_trade_event,
)
from market_connector.exchanges.coinbase.market_stream import BOOK_CHANNEL, TRADES_CHANNEL
from market_connector.exchanges.coinbase.schemas.ws import Level2Event, MarketTradesEvent
from market_connector.ws_models.decoder import WsMessageKind

if TYPE_CHECKING:
    from collections.abc import Callable

    from market_connector.exchanges.coinbase.mixins.protocols import HasReady, HasRest, HasWs
    from market_connector.primitives import OrderBookUpdate, TradeEvent

logger = logging.getLogger(__name__)

_WIRE_CHANNEL = {BOOK_CHANNEL: "level2", TRADES_CHANNEL: "market_trades"}


_Entry = tuple[str, "Callable[[dict[str, Any]], None]"]  # (product_id, handler)


def _drain_management(ws: Any) -> None:
    """Empty the socket's acknowledgment queue, logging rejections (it is otherwise unbounded)."""
    queue = getattr(ws, "management_messages", None)
    if queue is None:
        return
    while True:
        try:
            msg = queue.get_nowait()
        except Exception:  # asyncio.QueueEmpty
            return
        if getattr(msg, "kind", None) == WsMessageKind.ERROR:
            logger.warning("Coinbase market socket reported an error: %r", msg)


def replay_frames(host: Any) -> list[dict[str, Any]]:
    """Subscribe frames for every open (book/trade) context, one per channel and product."""
    fanout: dict[str, dict[int, _Entry]] = vars(host).get("_md_fanout", {})
    frames = []
    for channel, entries in fanout.items():
        for product in sorted({product for product, _ in entries.values()}):
            frames.append(
                {"type": "subscribe", "product_ids": [product], "channel": _WIRE_CHANNEL[channel]}
            )
    return frames


async def _await_rejection(ws: Any, product_id: str, timeout: float) -> str | None:
    """Wait up to *timeout* for the venue's answer; return the error text if it rejected.

    Returns as soon as any acknowledgment arrives; an error that names *product_id* is a
    rejection. Silence (or other products' errors) lets entry proceed.
    """
    queue = getattr(ws, "management_messages", None)
    if queue is None:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (remaining := deadline - loop.time()) > 0:
        try:
            msg = await asyncio.wait_for(queue.get(), remaining)
        except TimeoutError:
            return None
        if msg.kind == WsMessageKind.SUBSCRIBE_ACK:
            return None
        if msg.kind == WsMessageKind.ERROR:
            if product_id in (msg.error or ""):
                return msg.error or "rejected"
            logger.warning("Coinbase market socket reported an error: %r", msg)
    return None


class _Subscription:
    """One ``subscribe_*`` context: fan-out registration plus the wire subscribe frame."""

    ack_wait: float = 0.5  # seconds entry waits for the venue's ack/error; silence still enters

    def __init__(
        self,
        host: Any,
        channel: str,
        product_id: str,
        handler: Callable[[dict[str, Any]], None],
        on_enter: Callable[[], None] | None = None,
    ) -> None:
        self._host = host
        self._channel = channel
        self._product_id = product_id
        self._handler = handler
        self._on_enter = on_enter

    def _frame(self, type_: str) -> dict[str, Any]:
        return {
            "type": type_,
            "product_ids": [self._product_id],
            "channel": _WIRE_CHANNEL[self._channel],
        }

    def _entries(self) -> dict[int, _Entry]:
        fanout: dict[str, dict[int, _Entry]] = vars(self._host).setdefault("_md_fanout", {})
        return fanout.setdefault(self._channel, {})

    async def __aenter__(self) -> None:
        ws = self._host._ws
        entries = self._entries()
        if not entries:

            def _fan_out(payload: dict[str, Any]) -> None:
                # One failing handler must not starve the others of this frame.
                for _product, handler in list(entries.values()):
                    try:
                        handler(payload)
                    except Exception:
                        logger.exception("Coinbase market-data handler failed")

            ws.subscribe(self._channel, None, _fan_out)
        if self._on_enter is not None:
            self._on_enter()
        entries[id(self)] = (self._product_id, self._handler)
        _drain_management(ws)  # stale acks must not answer this subscribe
        try:
            await ws.send(self._frame("subscribe"))
        except BaseException:
            # The frame may have reached Coinbase before send failed or was cancelled.
            await self._release()
            raise
        await self._confirm(ws, entries)

    async def _confirm(self, ws: Any, entries: dict[int, _Entry]) -> None:
        try:
            error = await _await_rejection(ws, self._product_id, self.ack_wait)
        except BaseException:
            await self._release()
            raise
        if error is None:
            return
        entries.pop(id(self), None)  # the venue never subscribed it: no unsubscribe either
        if not entries:
            ws.unsubscribe(self._channel, None)
        raise SubscriptionRejectedError(
            f"Coinbase rejected subscribe for {self._product_id}: {error}"
        )

    async def __aexit__(self, *_exc: object) -> None:
        await self._release()
        _drain_management(self._host._ws)

    async def _release(self) -> None:
        """Drop the local route; unsubscribe on the wire only for the product's last context."""
        entries = self._entries()
        entries.pop(id(self), None)
        if not entries:
            self._host._ws.unsubscribe(self._channel, None)
        if any(product == self._product_id for product, _ in entries.values()):
            return
        with contextlib.suppress(Exception):
            await self._host._ws.send(self._frame("unsubscribe"))


class SubscriptionsMixin:
    _now_ns: Callable[[], int] = staticmethod(time.time_ns)

    async def subscribe_orderbook(
        self: HasWs & HasRest & HasReady,  # type: ignore[valid-type]
        trading_pair: str,
        callback: Callable[[OrderBookUpdate], None],
    ) -> Any:
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        product_id = to_exchange_pair(trading_pair)
        update_id_counter = [0]
        seen_gaps: list[int | None] = [None]
        now_ns = self._now_ns
        decoder = getattr(self, "_ws_market_decoder", None)

        def _baseline() -> None:
            # Gaps from here on count, including ones on non-book frames before the first book
            # frame; gaps before the subscription existed are moot.
            if decoder is not None:
                seen_gaps[0] = decoder.gap_count

        def _dispatch(payload: dict[str, Any]) -> None:
            gap_count = payload["gap_count"]
            if seen_gaps[0] is None:  # no decoder to baseline from: first frame seen
                seen_gaps[0] = gap_count - (1 if payload["frame_gap"] else 0)
            exch_ts_ns = rfc3339_to_ns(payload["timestamp"])
            for evt in payload["events"]:
                if evt.get("product_id") != product_id:
                    continue
                level2_evt = Level2Event.model_validate(evt)
                update_id_counter[0] += 1
                gap_before = gap_count > seen_gaps[0]
                seen_gaps[0] = gap_count
                callback(
                    to_orderbook_update(
                        level2_evt,
                        update_id=update_id_counter[0],
                        venue_seq=payload["sequence_num"],
                        gap_before=gap_before,
                        exch_ts_ns=exch_ts_ns,
                        recv_ts_ns=now_ns(),
                    )
                )

        return _Subscription(self, BOOK_CHANNEL, product_id, _dispatch, _baseline)

    async def subscribe_trades(
        self: HasWs & HasReady,  # type: ignore[valid-type]
        trading_pair: str,
        callback: Callable[[TradeEvent], None],
    ) -> Any:
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        product_id = to_exchange_pair(trading_pair)
        now_ns = self._now_ns

        def _dispatch(payload: dict[str, Any]) -> None:
            for evt in payload["events"]:
                mte = MarketTradesEvent.model_validate(evt)
                for trade in mte.trades:
                    if trade.product_id != product_id:
                        continue
                    callback(to_trade_event(trade, recv_ts_ns=now_ns()))

        return _Subscription(self, TRADES_CHANNEL, product_id, _dispatch)
