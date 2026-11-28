"""Runtime-checkable gateway protocols for the exchange gateway framework.

Connectors implement ExchangeGateway. Consumers depend on the protocol,
never on a concrete connector class.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager as AsyncContextManager
    from decimal import Decimal

    from data_type_primitives import LinkedCancelOutcome, LinkedOrderSpec, OrderState

    from market_connector.capabilities import OrderCapabilities
    from market_connector.contracts.instrument import InstrumentRef
    from market_connector.contracts.protocols import ContractResolver
    from market_connector.hb_compat.primitives import CanonicalOrderType, CanonicalTradeType
    from market_connector.primitives import (
        CandleData,
        OpenOrder,
        OrderBookSnapshot,
        OrderBookUpdate,
        OrderType,
        TradeEvent,
        TradeType,
    )
    from market_connector.transport.protocols import (
        RequestTransport,
        StreamTransport,
        Transport,
    )

# Note: @runtime_checkable isinstance checks verify method *names* only,
# not parameter types or return types. Use mypy for full type checking.


@runtime_checkable
class HasCapabilities(Protocol):
    """Gateway that declares the order features it supports."""

    @property
    def order_capabilities(self) -> OrderCapabilities: ...


@runtime_checkable
class BracketHandle(Protocol):
    """Read-only view of a placed bracket (entry plus one or two exits)."""

    @property
    def group_id(self) -> str | int: ...

    @property
    def entry_client_id(self) -> str | int: ...

    @property
    def take_profit_client_id(self) -> str | int | None: ...

    @property
    def stop_loss_client_id(self) -> str | int | None: ...

    @property
    def emulated(self) -> bool: ...


@runtime_checkable
class OcoHandle(Protocol):
    """Read-only view of a placed OCO group; ids follow ``LinkedOrderSpec.ordered_legs()``."""

    @property
    def group_id(self) -> str | int: ...

    @property
    def leg_client_ids(self) -> tuple[str | int, ...]: ...

    @property
    def emulated(self) -> bool: ...


@runtime_checkable
class SupportsBracket(Protocol):
    """Gateway that places bracket orders (entry with take-profit and/or stop-loss)."""

    async def place_bracket(
        self,
        target: str | InstrumentRef,
        spec: LinkedOrderSpec,
        *,
        options: Mapping[str, Any] | None = None,
    ) -> BracketHandle: ...

    async def cancel_linked(self, handle: BracketHandle) -> LinkedCancelOutcome: ...


@dataclass(frozen=True)
class LegSnapshot:
    """Point-in-time state of one leg of a linked order, found by id or link tag.

    ``venue_order_id`` is the exchange's own order id (lets callers reconcile by it);
    ``group_id`` is the link group the leg belongs to, when it can be decoded.
    ``trigger_level`` / ``limit_level`` are the absolute levels a trailing trigger resolved to
    when it fired (``None`` before that, or when the venue does not report them).
    """

    client_order_id: str
    link_tag: str | None
    state: OrderState
    filled: Decimal
    venue_order_id: str | None = None
    group_id: str | None = None
    trigger_level: Decimal | None = None
    limit_level: Decimal | None = None


@runtime_checkable
class SupportsLegLookup(Protocol):
    """Gateway that finds legs of linked orders by client id or link tag."""

    async def get_leg(
        self,
        target: str,
        *,
        client_order_id: str | None = None,
        link_tag: str | None = None,
    ) -> LegSnapshot | None: ...

    async def list_open_legs(
        self, target: str, *, group: str | None = None
    ) -> Sequence[LegSnapshot]:
        """Open legs on ``target``; with ``group``, only legs of that link group."""
        ...


@dataclass(frozen=True)
class LegFill:
    """One fill of a leg, with the leg's running total.

    Link tag contract (hb-market-connector#344): a link tag (``client_order_id``) MUST be
    unique per placement; reusing one is unsupported. ``LegFill`` carries no placement
    identity, and the shared layer (``LegFillLedger``, ``ReplaySubscriber``, async
    delivery coalescing) keys on ``client_order_id`` alone. Venue hubs key on their own
    ids (the Coinbase gate on the exchange order id, Kraken on the order instance).

    Reuse window: if a tag is reused while a late-subscriber replay (#331) is pending, or
    while an async subscriber's backlog is coalescing (Coinbase: over its queue cap;
    Kraken: whenever a callback is in flight; IB: whenever a pending fill is queued
    behind an in-flight callback, provided the reused tag's cumulative has risen above
    the previous placement's retained total so that ``LegFillLedger.record`` accepts it),
    fills of the new placement can be merged with, or masked by, the previous
    placement's fills. The replay floor is the previous placement's cumulative, so a
    lower ``cumulative_filled`` from the new placement is treated as a regression and
    dropped for that subscriber. In coalescing, the newer fill of the tag replaces the
    older one, so the previous placement's last queued fill can be skipped. Coalescing
    applies only to callbacks the hub classifies as async: Kraken recognizes coroutine
    functions only (a callable object with ``async def __call__`` is invoked as a sync
    callback, so its coroutines run unserialized and uncoalesced); Coinbase and IB also
    recognize an async ``__call__``.

    Outside that window: Kraken and Coinbase deliver the new placement as a new, lower
    sequence (``ledger.put`` overwrites; pinned by
    ``test_late_subscriber_receives_fills_of_a_reused_tag``). Interactive Brokers
    records through ``LegFillLedger.record``, which drops any fill not above the tag's
    retained cumulative, so a reused tag stays silent until it exceeds the old total;
    only IB logs the #333 WARNING (placement id = permId). The WARNING is a guard, not a
    tolerance mechanism.

    Not fixed, by decision: the alternatives were a placement identity on ``LegFill``
    (a cross-venue protocol change) and resetting per-tag state when a placement is
    registered under an existing tag. Callers must supply unique tags.

    Attributes:
        client_order_id: The caller-supplied link tag (e.g. ``mcl-<group>-<leg>``). On
            Kraken and Coinbase it equals ``get_leg(...).client_order_id``; on IB the
            snapshot's ``client_order_id`` is ``str(orderId)``, so match IB fills on
            ``get_leg(...).link_tag`` (hb-market-connector#335). It is not what
            ``place_order``/``place_bracket`` return (IB: an ``OrderHandle`` with the int
            ``orderId``; Kraken: the txid ``str``, or a ``KrakenBracket`` with the int
            userref ``entry_client_id``). Key fills on the tag you supplied. Coinbase emits
            fills only for link-codec ids; IB and Kraken also for any other non-empty
            ``orderRef`` / ``cl_ord_id`` (Kraken: or negative userref). Exception: on
            Kraken's hummingbot-core ``buy``/``sell`` path it is the core's own order id,
            which ``buy``/``sell`` also return.
        cumulative_filled: The leg's total base volume filled so far, strictly increasing
            within one placement. On Kraken and Coinbase a new placement reusing a tag
            starts a new, lower sequence; IB currently drops a lower cumulative for a
            reused tag (see hb-market-connector#333). Order and dedupe by this field,
            not by ``timestamp``; the ledger and replay floor compare it, never the
            timestamp.
        last_price: Price of this fill (Coinbase: the order's average fill price).
        timestamp: Unix epoch seconds as a float, but the clock differs by venue. IB: venue
            execution time via ``datetime.timestamp()``. Kraken: venue trade time, except
            fills synthesised from order-status updates, which use local time. Coinbase:
            local time a REST poll saw the fill; the delay after execution is not bounded
            by one poll interval (polling is serial and request time and retries add).
            Not comparable across venues or with local clocks without tolerance, and not
            monotonic.
        fill_id: Venue trade id; ``None`` when there is none (always on Coinbase, and on
            Kraken status-synthesised fills).
    """

    client_order_id: str
    cumulative_filled: Decimal
    last_price: Decimal
    timestamp: float
    fill_id: str | None = None


@runtime_checkable
class SupportsLegFills(Protocol):
    """Gateway that pushes per-leg cumulative fills to subscribers."""

    def subscribe_leg_fills(
        self, callback: Callable[[LegFill], Awaitable[None] | None]
    ) -> Callable[[], None]:
        """Register ``callback`` (sync or async); returns an idempotent unsubscribe.

        A new subscriber receives the latest known cumulative per leg, delivered after
        this call returns (never inline), then live fills. The replay is best-effort
        within a bounded per-venue record (oldest legs evicted first); ``get_leg``
        remains the catch-up for evicted legs. A live fill whose cumulative is not above
        the replayed value is not re-emitted to that subscriber.
        """
        ...


@runtime_checkable
class SupportsOco(Protocol):
    """Gateway that places OCO (one-cancels-other) groups."""

    async def place_oco(
        self,
        target: str | InstrumentRef,
        spec: LinkedOrderSpec,
        *,
        options: Mapping[str, Any] | None = None,
    ) -> OcoHandle: ...

    async def cancel_linked(self, handle: OcoHandle) -> LinkedCancelOutcome: ...


@runtime_checkable
class ExecutionGateway(Protocol):
    """Protocol for order execution operations."""

    async def place_order(
        self,
        trading_pair: str,
        order_type: OrderType | CanonicalOrderType | str,
        side: TradeType | CanonicalTradeType | str,
        amount: Decimal,
        price: Decimal | None,
    ) -> str:
        pass

    async def cancel_order(self, trading_pair: str, client_order_id: str) -> bool:
        pass

    async def get_open_orders(self, trading_pair: str) -> list[OpenOrder]:
        pass

    async def get_balance(self, currency: str) -> Decimal:
        pass


@runtime_checkable
class MarketDataGateway(Protocol):
    """Protocol for market data operations."""

    async def get_orderbook(self, trading_pair: str) -> OrderBookSnapshot:
        pass

    async def get_candles(self, trading_pair: str, interval: str, limit: int) -> list[CandleData]:
        pass

    async def get_mid_price(self, trading_pair: str) -> Decimal:
        pass

    async def subscribe_orderbook(
        self,
        trading_pair: str,
        callback: Callable[[OrderBookUpdate], None],
    ) -> AsyncContextManager:
        pass

    async def subscribe_trades(
        self,
        trading_pair: str,
        callback: Callable[[TradeEvent], None],
    ) -> AsyncContextManager:
        pass


@runtime_checkable
class ExchangeGateway(ExecutionGateway, MarketDataGateway, Protocol):
    """Composite protocol: execution + market data + lifecycle."""

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    @property
    def ready(self) -> bool:
        return False


@runtime_checkable
class TransportAwareGateway(ExchangeGateway, Protocol):
    """Extension of ExchangeGateway for exchanges that expose typed
    transport slots and (optionally) a structured-contract resolver.

    Existing gateways (Coinbase, Kraken) that do not declare these slots
    continue to satisfy ExchangeGateway unchanged. New gateways
    (Interactive Brokers) implement TransportAwareGateway.
    """

    rest_transport: RequestTransport | None
    stream_transport: StreamTransport | None
    unified_transport: Transport | None
    contract_resolver: ContractResolver | None
