"""SubscriptionsMixin: subscribe_orderbook and subscribe_trades for IbGatewayGateway."""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from market_connector.exchanges.interactive_brokers._exec_ids import effective_fill_time
from market_connector.exchanges.interactive_brokers._ib_numbers import decimal_or_none, size_or_none
from market_connector.exchanges.interactive_brokers.mixins._targets import resolve_target
from market_connector.exchanges.interactive_brokers.transport import _native
from market_connector.hb_compat.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from market_connector.contracts.instrument import InstrumentRef
    from market_connector.exchanges.interactive_brokers.mixins.protocols import (
        HasContractResolver,
        HasIbTransport,
    )
    from market_connector.exchanges.interactive_brokers.transport import DepthBook
    from market_connector.primitives import ConnectorPair

_log = get_logger(__name__)

# Module-level state for synthetic trade ID generation.
# Maps (conId, second_epoch) -> counter for unique trade IDs.
_TRADE_ID_COUNTERS: dict[tuple[int, int], int] = {}


def _synthetic_trade_id(
    tick_counter: dict[tuple[int, int], int],
    con_id: int,
    tick_ns: int,
) -> str:
    """Generate f"{con_id}:{tick_ns}:{counter}" with per-(conId, second) counter.

    Counter increments when two ticks share the same nanosecond timestamp.
    Resets (key removed) when the second changes.
    """
    second = tick_ns // 1_000_000_000
    key = (con_id, second)
    count = tick_counter.get(key, 0)
    tick_counter[key] = count + 1
    # Remove stale keys from previous seconds to bound dict growth.
    stale = [k for k in tick_counter if k[1] < second]
    for k in stale:
        del tick_counter[k]
    return f"{con_id}:{tick_ns}:{count}"


class SubscriptionsMixin:
    """Mixin providing streaming subscription methods for IbGatewayGateway.

    Self-type contract: concrete class must satisfy HasIbTransport and HasContractResolver.
    Instance must have _tick_counter: dict initialized in __init__.
    """

    @asynccontextmanager
    async def subscribe_orderbook(
        self: HasIbTransport & HasContractResolver,  # type: ignore[valid-type]
        trading_pair: InstrumentRef | ConnectorPair,
        callback: Callable[[object], None],
    ) -> AsyncGenerator[None, None]:
        """Stream DOM depth updates via IB reqMktDepth.

        Accepts an InstrumentRef for non-stock asset classes (crypto/forex/futures);
        pair strings still resolve as STOCK. Update label is "SYMBOL-QUOTE" for an
        InstrumentRef with a quote currency, the bare symbol otherwise, and the pair
        string unchanged.
        Yields control to the caller; cleanup (handle.close()) runs on any exit.
        """
        contract, label = await resolve_target(trading_pair, self._contract_resolver)

        def _on_dom_update(book: DepthBook) -> None:
            try:
                # The transport delivers its own book; ib_async's domBids/domAsks are not used.
                bids = list(book.bids)
                asks = list(book.asks)
                # Late import to avoid circular dep.
                from market_connector.primitives import OrderBookUpdate  # noqa: PLC0415

                # Each delivery is the full current book, so it replaces consumer state.
                callback(
                    OrderBookUpdate(
                        trading_pair=label,
                        bids=bids,
                        asks=asks,
                        update_id=0,
                        is_snapshot=True,
                    )
                )
            except Exception:
                _log.warning(
                    "Exception in subscribe_orderbook callback for %s", label, exc_info=True
                )

        handle = self._transport.subscribe("depth", contract, _on_dom_update)
        try:
            yield
        finally:
            handle.close()

    @asynccontextmanager
    async def subscribe_trades(
        self: HasIbTransport & HasContractResolver,  # type: ignore[valid-type]
        trading_pair: InstrumentRef | ConnectorPair,
        callback: Callable[[object], None],
    ) -> AsyncGenerator[None, None]:
        """Stream trade tick updates via IB reqTickByTickData.

        Accepts an InstrumentRef for non-stock asset classes (crypto/forex/futures);
        pair strings still resolve as STOCK. Event label is "SYMBOL-QUOTE" for an
        InstrumentRef with a quote currency, the bare symbol otherwise, and the pair
        string unchanged.
        Yields control to the caller; cleanup (handle.close()) runs on any exit.
        """
        contract, label = await resolve_target(trading_pair, self._contract_resolver)

        def _on_tick(tick: object) -> None:
            try:
                # ib_async TickByTickAllLast: time (datetime), price, size, exchange, conditions.
                # An unset price or size skips the tick; an unset or epoch time takes receipt time.
                price = decimal_or_none(tick.price)  # type: ignore[attr-defined]
                amount = size_or_none(tick.size)  # type: ignore[attr-defined]
                if price is None or amount is None:
                    return
                broker_time = effective_fill_time(tick.time, None)  # type: ignore[attr-defined]
                timestamp = time.time() if broker_time is None else broker_time.timestamp()
                tick_ns = int(timestamp * 1e9)
                trade_id = _synthetic_trade_id(self._tick_counter, _native(contract).conId, tick_ns)
                # Late import to avoid circular dep.
                from market_connector.primitives import TradeEvent, TradeType  # noqa: PLC0415

                # IB's AllLast ticks don't expose side; default BUY (Stage 3 limitation).
                callback(
                    TradeEvent(
                        trading_pair=label,
                        exchange_trade_id=trade_id,
                        price=price,
                        amount=amount,
                        side=TradeType.BUY,
                        timestamp=timestamp,
                    )
                )
            except Exception:
                _log.warning("Exception in subscribe_trades callback for %s", label, exc_info=True)

        handle = self._transport.subscribe("trades", contract, _on_tick)
        try:
            yield
        finally:
            handle.close()
