"""SubscriptionsMixin: WebSocket orderbook and trade subscriptions via Coinbase WS API.

Conforms to ``MarketDataSubscriptionContract`` (#368). Frames are decoded by
:class:`~market_connector.exchanges.coinbase.market_stream.CoinbaseMarketDecoder` and routed
by envelope channel (``l2_data`` / ``market_trades``, pair ``None``); one routing entry per
channel fans out to every subscribed product. Entering a context sends the wire subscribe
frame; leaving it sends the unsubscribe (best-effort) and drops the handler.
"""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any

from market_connector.exceptions import GatewayNotStartedError
from market_connector.exchanges.coinbase.converters import (
    rfc3339_to_ns,
    to_exchange_pair,
    to_orderbook_update,
    to_trade_event,
)
from market_connector.exchanges.coinbase.market_stream import BOOK_CHANNEL, TRADES_CHANNEL
from market_connector.exchanges.coinbase.schemas.ws import Level2Event, MarketTradesEvent

if TYPE_CHECKING:
    from collections.abc import Callable

    from market_connector.exchanges.coinbase.mixins.protocols import HasReady, HasRest, HasWs
    from market_connector.primitives import OrderBookUpdate, TradeEvent

_WIRE_CHANNEL = {BOOK_CHANNEL: "level2", TRADES_CHANNEL: "market_trades"}


class _Subscription:
    """One ``subscribe_*`` context: fan-out registration plus the wire subscribe frame."""

    def __init__(
        self,
        host: Any,
        channel: str,
        product_id: str,
        handler: Callable[[dict[str, Any]], None],
    ) -> None:
        self._host = host
        self._channel = channel
        self._product_id = product_id
        self._handler = handler

    def _frame(self, type_: str) -> dict[str, Any]:
        return {
            "type": type_,
            "product_ids": [self._product_id],
            "channel": _WIRE_CHANNEL[self._channel],
        }

    def _handlers(self) -> dict[int, Callable[[dict[str, Any]], None]]:
        fanout: dict[str, dict[int, Callable[[dict[str, Any]], None]]]
        fanout = vars(self._host).setdefault("_md_fanout", {})
        return fanout.setdefault(self._channel, {})

    async def __aenter__(self) -> None:
        ws = self._host._ws
        handlers = self._handlers()
        if not handlers:

            def _fan_out(payload: dict[str, Any]) -> None:
                for handler in list(handlers.values()):
                    handler(payload)

            ws.subscribe(self._channel, None, _fan_out)
        handlers[id(self)] = self._handler
        try:
            await ws.send(self._frame("subscribe"))
        except BaseException:
            self._drop()
            raise

    async def __aexit__(self, *_exc: object) -> None:
        self._drop()
        with contextlib.suppress(Exception):
            await self._host._ws.send(self._frame("unsubscribe"))

    def _drop(self) -> None:
        handlers = self._handlers()
        handlers.pop(id(self), None)
        if not handlers:
            self._host._ws.unsubscribe(self._channel, None)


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

        def _dispatch(payload: dict[str, Any]) -> None:
            gap_count = payload["gap_count"]
            if seen_gaps[0] is None:  # first frame this subscription sees: earlier gaps are moot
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

        return _Subscription(self, BOOK_CHANNEL, product_id, _dispatch)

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
