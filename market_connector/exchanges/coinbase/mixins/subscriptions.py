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
import functools
import logging
import re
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


def _names(text: str, product_id: str) -> bool:
    """True when *text* names *product_id* as a whole token (``BTC-USD`` is not ``BTC-USDT``)."""
    return re.search(rf"(?<![A-Za-z0-9-]){re.escape(product_id)}(?![A-Za-z0-9-])", text) is not None


def _acked(payload: Any) -> list[tuple[str, str]]:
    """``(wire channel, product)`` pairs a ``subscriptions`` acknowledgment lists."""
    pairs: list[tuple[str, str]] = []
    for event in payload if isinstance(payload, list) else []:
        subs = event.get("subscriptions") if isinstance(event, dict) else None
        if not isinstance(subs, dict):
            continue
        for channel, products in subs.items():
            pairs.extend((channel, p) for p in products if isinstance(p, str))
    return pairs


class _Management:
    """Single consumer of the market socket's acknowledgment queue (one per gateway).

    The queue is otherwise unbounded and shared by every concurrent subscribe, so each reply is
    dispatched to the request it names: an ack resolves the waiters of the ``(channel, product)``
    pairs it lists, an error those of the products it names. An error naming a product that is
    already subscribed (a late rejection, or a rejected replay after a reconnect) drops that
    product's local routes so it is not replayed again; the subscriber's callback just stops
    receiving, and a warning is logged (there is no error channel into an open context).
    """

    def __init__(self, host: Any) -> None:
        self._host = host
        self._pending: dict[tuple[str, str], list[asyncio.Future[str | None]]] = {}
        self._task: asyncio.Task[None] | None = None

    def ensure_running(self, ws: Any) -> bool:
        queue = getattr(ws, "management_messages", None)
        if queue is None:
            return False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._pump(queue))
        return True

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def expect(
        self, ws: Any, wire_channel: str, product_id: str
    ) -> asyncio.Future[str | None] | None:
        """Register interest in the reply to a subscribe about to be sent (None: no queue)."""
        if not self.ensure_running(ws):
            return None
        fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._pending.setdefault((wire_channel, product_id), []).append(fut)
        return fut

    def forget(self, wire_channel: str, product_id: str, fut: asyncio.Future[str | None]) -> None:
        waiters = self._pending.get((wire_channel, product_id), [])
        if fut in waiters:
            waiters.remove(fut)
        if not waiters:
            self._pending.pop((wire_channel, product_id), None)

    async def _pump(self, queue: Any) -> None:
        while True:
            msg = await queue.get()
            try:
                self._handle(msg)
            except Exception:
                logger.exception("Coinbase market management message failed: %r", msg)

    def _resolve(self, key: tuple[str, str], result: str | None) -> None:
        for fut in self._pending.pop(key, []):
            if not fut.done():
                fut.set_result(result)

    def _handle(self, msg: Any) -> None:
        kind = getattr(msg, "kind", None)
        if kind == WsMessageKind.SUBSCRIBE_ACK:
            for key in _acked(msg.payload):
                self._resolve(key, None)
        elif kind == WsMessageKind.ERROR:
            text = msg.error or "rejected"
            named = [key for key in list(self._pending) if _names(text, key[1])]
            for key in named:
                self._resolve(key, text)
            if not named and not self._drop_subscribed(text):
                logger.warning("Coinbase market socket reported an error: %r", msg)

    def _drop_subscribed(self, text: str) -> bool:
        """Drop the routes of already-subscribed products an error names; True if any were."""
        ws = self._host._ws
        fanout: dict[str, dict[int, _Entry]] = vars(self._host).get("_md_fanout", {})
        dropped = False
        for channel, entries in fanout.items():
            gone = [k for k, (product, _) in entries.items() if _names(text, product)]
            for key in gone:
                product, _ = entries.pop(key)
                dropped = True
                logger.warning(
                    "Coinbase rejected the %s subscription for %s (%s); it is dropped and will "
                    "not be replayed",
                    channel,
                    product,
                    text,
                )
            if gone and not entries:
                ws.unsubscribe(channel, None)
        return dropped


def _management(host: Any) -> _Management:
    mgmt: _Management = vars(host).setdefault("_md_management", _Management(host))
    return mgmt


async def stop_management(host: Any) -> None:
    """Stop the acknowledgment consumer (gateway stop)."""
    mgmt = vars(host).get("_md_management")
    if mgmt is not None:
        await mgmt.stop()


def _active(host: Any, channel: str, product_id: str) -> bool:
    entries = vars(host).get("_md_fanout", {}).get(channel, {})
    return any(product == product_id for product, _ in entries.values())


def _pending(host: Any) -> set[str]:
    """Book products awaiting their resync snapshot (#373)."""
    pending: set[str] = vars(host).setdefault("_md_resync", set())
    return pending


def _frame(type_: str, product_id: str) -> dict[str, Any]:
    return {"type": type_, "product_ids": [product_id], "channel": _WIRE_CHANNEL[BOOK_CHANNEL]}


def _start_resync(host: Any) -> None:
    """In-session sequence gap: every book product not already resyncing resyncs (#373).

    Coinbase sends a snapshot only on subscribe, so the book is unsubscribed and resubscribed
    (as Kraken does on a checksum mismatch). ``sequence_num`` is per connection, so the gap
    concerns every product. Runs from the decoder, ahead of dispatch of the gap frame itself.
    """
    pending = _pending(host)
    entries = vars(host).get("_md_fanout", {}).get(BOOK_CHANNEL, {})
    products = sorted({product for product, _ in entries.values()} - pending)
    if not products:
        return
    pending.update(products)
    task = asyncio.create_task(_resync(host, products))
    tasks: set[asyncio.Task[None]] = vars(host).setdefault("_md_resync_tasks", set())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _resync(host: Any, products: list[str]) -> None:
    ws = host._ws
    pending = _pending(host)
    for product in products:
        try:
            for type_ in ("unsubscribe", "subscribe"):
                if product not in pending or not _active(host, BOOK_CHANNEL, product):
                    break  # exited or reconnected meanwhile: nothing more to send
                await ws.send(_frame(type_, product))
        except Exception:
            pending.discard(product)  # let a later gap retry
            logger.exception("Coinbase book resync failed for %s", product)


async def replay_subscriptions(host: Any, send: Callable[[dict[str, Any]], Any]) -> None:
    """Re-send the subscribe frame of every open context on a freshly opened socket.

    Runs from ``on_connected`` (the listen loop is not started yet). A context may exit while
    the frames go out, so each one is re-checked just before it is sent, and a frame whose
    context left meanwhile is unsubscribed at the end (the connector is not "connected" yet,
    so the context's own unsubscribe could not be sent). Local routes are restored too:
    ``disconnect()`` clears them while contexts can outlive a gateway stop/start.
    """
    ws = host._ws
    for task in list(vars(host).get("_md_resync_tasks", ())):
        task.cancel()  # a resync of the old socket: the replay below subscribes afresh
    _pending(host).clear()
    _management(host).ensure_running(ws)  # consumes the replay acks / rejections
    fanout: dict[str, dict[int, _Entry]] = vars(host).get("_md_fanout", {})
    routes: dict[str, Callable[[dict[str, Any]], None]] = vars(host).get("_md_routes", {})
    sent: list[tuple[str, str]] = []
    for channel in list(fanout):
        if fanout[channel] and channel in routes:
            ws.subscribe(channel, None, routes[channel])
        for product in sorted({product for product, _ in fanout[channel].values()}):
            if not _active(host, channel, product):
                continue
            wire = _WIRE_CHANNEL[channel]
            await send({"type": "subscribe", "product_ids": [product], "channel": wire})
            sent.append((channel, product))
    for channel, product in sent:
        if not _active(host, channel, product):
            frame = {
                "type": "unsubscribe",
                "product_ids": [product],
                "channel": _WIRE_CHANNEL[channel],
            }
            with contextlib.suppress(Exception):
                await send(frame)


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
                if self._channel == BOOK_CHANNEL:  # the resync snapshot ends the drop window
                    for evt in payload["events"]:
                        if evt.get("type") == "snapshot":
                            _pending(self._host).discard(evt.get("product_id"))

            ws.subscribe(self._channel, None, _fan_out)
            vars(self._host).setdefault("_md_routes", {})[self._channel] = _fan_out
        decoder = getattr(self._host, "_ws_market_decoder", None)
        if self._channel == BOOK_CHANNEL and decoder is not None:
            decoder.on_gap = functools.partial(_start_resync, self._host)
        if self._on_enter is not None:
            self._on_enter()
        entries[id(self)] = (self._product_id, self._handler)
        mgmt = _management(self._host)
        wire = _WIRE_CHANNEL[self._channel]
        reply = mgmt.expect(ws, wire, self._product_id)
        try:
            await ws.send(self._frame("subscribe"))
        except BaseException:
            # The frame may have reached Coinbase before send failed or was cancelled.
            if reply is not None:
                mgmt.forget(wire, self._product_id, reply)
            await self._release()
            raise
        if reply is not None:
            await self._confirm(mgmt, wire, reply, ws, entries)

    async def _confirm(
        self,
        mgmt: _Management,
        wire: str,
        reply: asyncio.Future[str | None],
        ws: Any,
        entries: dict[int, _Entry],
    ) -> None:
        try:
            error = await asyncio.wait_for(reply, self.ack_wait)
        except TimeoutError:
            error = None  # silence: enter; a later rejection drops the routes (see _Management)
        except BaseException:
            await self._release()
            raise
        finally:
            mgmt.forget(wire, self._product_id, reply)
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

    async def _release(self) -> None:
        """Drop the local route; unsubscribe on the wire only for the product's last context."""
        entries = self._entries()
        entries.pop(id(self), None)
        if not entries:
            self._host._ws.unsubscribe(self._channel, None)
        if any(product == self._product_id for product, _ in entries.values()):
            return
        if self._channel == BOOK_CHANNEL:
            _pending(self._host).discard(self._product_id)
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
                if product_id in _pending(self) and evt.get("type") != "snapshot":
                    continue  # resync pending (#373): drop until the fresh snapshot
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
