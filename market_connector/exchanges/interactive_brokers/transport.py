"""IbGatewayTransport: connection wrapper around ib_async.IB.

Stage 1 implements connect/disconnect/is_connected only. Request and
subscribe are stubbed with NotImplementedError pointing to the stage that
will implement them.

Conforms to RequestTransport and StreamTransport; held in the
unified_transport slot of the gateway since one socket carries both
request/response (placeOrder, reqContractDetails) and streaming
(reqMktData callbacks) traffic.

Stage 2 adds _handle_registry and _error_router; wires IB.errorEvent.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ib_async import IB
else:
    # ib_async is an optional dependency; the runtime import is guarded so the
    # module can be imported without the package installed when running tests
    # that don't actually instantiate the transport. Tests patch IB at the
    # module level.
    try:
        from ib_async import IB
    except ImportError:  # pragma: no cover - optional dep
        IB = None  # noqa: F841

from data_type_primitives import TriggerKind, TriggerReference

from market_connector.contracts.protocols import ResolvedContract
from market_connector.exceptions import UnsupportedOrderError
from market_connector.exchanges.interactive_brokers._error_router import _ErrorRouter
from market_connector.exchanges.interactive_brokers._exec_ids import (
    _IB_EPOCH,
    effective_fill_time,
    parse_exec_id,
)
from market_connector.exchanges.interactive_brokers._ib_numbers import (
    decimal_from_str_or_none,
    decimal_or_none,
    size_or_none,
)
from market_connector.exchanges.interactive_brokers.exceptions import (
    ConnectionLostError,
    IbAccountConfigError,
    IbError,
    IbReadOnlyApiError,
    IbReadOnlyModeError,
    IbVersionIncompatibleError,
    LinkedOrderRejectedError,
    ManagedAccountsUnavailableError,
    MarketDataLinesExhaustedError,
    MarketDataPermissionError,
    MarketDataTimeoutError,
    OpenOrdersSyncError,
    OpenOrdersSyncTimeoutError,
    OrderRejectedError,
    PnlTimeoutError,
    WhatIfTimeoutError,
)
from market_connector.exchanges.interactive_brokers.linked_orders import OcaType
from market_connector.exchanges.interactive_brokers.pacing import IbPacer
from market_connector.hb_compat.event_bus import EventBus
from market_connector.hb_compat.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Hashable, Sequence

    from ib_async import Contract, Ticker

    from market_connector.contracts.instrument import InstrumentRef
    from market_connector.exchanges.interactive_brokers.linked_orders import IbBracket, IbOcaGroup
    from market_connector.exchanges.interactive_brokers.order_handle import OrderHandle
    from market_connector.exchanges.interactive_brokers.order_options import IbOrderOptions
    from market_connector.exchanges.interactive_brokers.pnl import IbPnL, IbPositionPnL
    from market_connector.exchanges.interactive_brokers.positions import IbPosition
    from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
    from market_connector.exchanges.interactive_brokers.what_if import IbWhatIfResult
    from market_connector.orders import HBOrder, TradeType

logger = get_logger(__name__)

# EventBus topic carrying ConnectionStateEvent payloads.
CONNECTION_TOPIC = "connection"

# Deferred resubscribe passes one trigger may chain (bounds failing-and-reopening subscribers).
_DEFERRED_PASSES = 1


def _stream_key(contract: Any) -> Hashable:
    """Registry key for an instrument: the native contract's ib_async identity.

    Aliases of one instrument (the native contract and any ResolvedContract wrapping it)
    share a key, so they share one stream, one IB request and one market-data line.
    """
    return _wire_key(contract)


def _fresh_copy(exc: Exception) -> Exception:
    """A new instance of *exc* (same type, args and attributes), so callers do not share one."""
    new = type(exc).__new__(type(exc))
    new.args = exc.args
    new.__dict__.update(exc.__dict__)
    return new


def _wire_key(contract: Any) -> Hashable:
    """Identity of ib_async's AllLast request: ``hash`` of the native contract.

    This is the key ib_async's subscription registry uses: the conId of a qualified non-BAG
    contract, the (legs, symbol, exchange) hash of a BAG whatever its conId.
    """
    return hash(_native(contract))


def _is_version_refusal(message: str) -> bool:
    """True for an ib_async client/server version refusal (non-retryable)."""
    lowered = message.lower()
    return "version must be" in lowered or "is older than" in lowered


def _is_retryable_connect_error(exc: BaseException) -> bool:
    """True for a connect timeout: builtin TimeoutError or ib_async's sync-request failure."""
    if isinstance(exc, TimeoutError):
        return True
    return type(exc) is ConnectionError and bool(exc.args) and isinstance(exc.args[0], list)


def _is_order_sync_timeout(exc: BaseException) -> bool:
    """True for ib_async's startup order-sync timeout (what READ_ONLY_API=yes causes)."""
    if type(exc) is not ConnectionError or not exc.args:
        return False
    first = exc.args[0]
    messages = first if isinstance(first, list) else exc.args
    return any(
        isinstance(m, str)
        and ("open orders request timed out" in m or "completed orders request timed out" in m)
        for m in messages
    )


def _current_task() -> asyncio.Task[Any] | None:
    """The running task, or None outside an event loop."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _native(contract: Any) -> Any:
    """Unwrap a ResolvedContract to the ib_async Contract IB calls expect."""
    return contract.native if isinstance(contract, ResolvedContract) else contract


class _WireDecimal(Decimal):
    """Decimal whose str() is positional, as IB's wire format needs.

    ib_async formats order Decimals via str(); stock Decimal emits '1E+2' / '1E-7'.
    """

    __slots__ = ()

    def __str__(self) -> str:
        return format(self, "f")


def _exact(value: Decimal) -> Any:
    """An order field as the exact Decimal (no float rounding).

    ib_async 2.1 annotates Order.totalQuantity as float but formats any value with str() on
    the wire; 3.0 types it Decimal. Typed Any so one call serves both stubs.
    """
    return _WireDecimal(value)


def _issue_request(ib: Any, kind: str, request: Callable[[], Ticker]) -> tuple[Ticker, int | None]:
    """Run an ib_async ticker *request*; return its ticker and the reqId sent on the wire.

    ib_async 3.0 removed ``Wrapper.ticker2ReqId`` (2.x) for a private subscription registry,
    but both draw the reqId from ``Client.getReqId()``, so that call is observed. *kind* is
    the 2.x registry key ("mktData", "mktDepth", "tickByTick"), consulted only when the
    request drew no id. None when neither source knows the id.
    """
    client = ib.client
    real = client.getReqId
    issued: list[int] = []

    def _spy() -> int:
        req_id: int = real()
        issued.append(req_id)
        return req_id

    client.getReqId = _spy
    try:
        ticker = request()
    finally:
        client.getReqId = real
    if issued:
        return ticker, issued[0]
    registry = getattr(ib.wrapper, "ticker2ReqId", None)
    return ticker, registry[kind].get(ticker) if registry is not None else None


@dataclass(frozen=True)
class ConnectionStateEvent:
    """Connection lifecycle notification published on CONNECTION_TOPIC.

    ``state`` is one of "connected", "disconnected", "reconnecting" or
    "data_lost". ``code`` carries the IB error code when one triggered it.
    """

    state: str
    code: int | None = None
    message: str = ""


@dataclass(frozen=True)
class IbServerInfo:
    """Server version negotiated at connect, against ib_async's client ceiling.

    ``max_client_version`` is None when ib_async does not expose it.
    ``at_client_ceiling`` means the server may offer features the client
    library cannot yet speak.
    """

    server_version: int
    max_client_version: int | None

    @property
    def at_client_ceiling(self) -> bool:
        ceiling = self.max_client_version
        return ceiling is not None and self.server_version >= ceiling


# EventBus topic carrying FarmStatusEvent payloads.
FARM_TOPIC = "farm"


@dataclass(frozen=True)
class FarmStatusEvent:
    """Data-farm status notification published on FARM_TOPIC.

    ``farm`` is "market", "hmds" or "secdef"; ``ok`` is False for the
    broken codes (2103/2105/2157) and True for the OK codes (2104/2106/2158).
    """

    farm: str
    ok: bool
    code: int
    message: str = ""


# EventBus topics carrying FillEvent / FeeEvent payloads.
FILL_TOPIC = "fill"
FEE_TOPIC = "fee"

# Upper bound on remembered execution ids (fills and fees each); oldest evicted first.
_MAX_TRACKED_EXECUTIONS = 10_000
_MAX_TRACKED_PERM_IDS = 4096
# Depth rows requested per side (reqMktDepth numRows); the own book is truncated to this.
_DEPTH_ROWS = 10

# Market-data permission codes reported against a persistent stream's reqId (issue #75).
# HARD: the stream can never produce data. SOFT: IB may still deliver partial data, so
# only a waiter that times out fails (with the remembered code and text).
_HARD_PERMISSION_CODES = frozenset({354})
_SOFT_PERMISSION_CODES = frozenset({2152, 10089, 10090})

# accountValues tags reported by get_account_summary.
_SUMMARY_TAGS = frozenset({"NetLiquidation", "GrossPositionValue", "TotalCashValue"})

# IB error 101: the account's market-data line allowance is used up (issue #104).
_MAX_TICKERS_CODE = 101
_DEPTH_HALTED_CODE = 316  # IB ended a market-depth subscription


@dataclass(frozen=True)
class FillEvent:
    """One execution of an order, published on FILL_TOPIC as soon as IB reports it.

    Fills are never buffered waiting for their commission: the fee follows as
    a separate :class:`FeeEvent` (same ``exec_id``) when IB sends the report,
    which may be much later. ``is_correction`` marks an execution IB re-sent
    with the same id prefix but a new final ``.NN`` segment (a trade bust or
    correction). ``reconciled`` marks fills recovered by the post-(re)connect
    executions query instead of the live stream.
    """

    exec_id: str
    order_id: int
    perm_id: int
    con_id: int
    symbol: str
    side: TradeType
    price: Decimal
    size: Decimal
    cum_qty: Decimal
    time: datetime
    account: str
    is_correction: bool = False
    reconciled: bool = False
    # ``Execution.orderRef`` as IB reported it; "" when absent (not guaranteed to survive, #312).
    order_ref: str = ""


@dataclass(frozen=True)
class FeeEvent:
    """Fee for an execution, published on FEE_TOPIC when IB's report arrives.

    Deliberately named "fee" rather than "commission": IB renamed its callback
    to ``commissionAndFeesReport``. Always published after (or independently
    of) the matching :class:`FillEvent`; deduplicated by full ``exec_id``.
    """

    exec_id: str
    order_id: int
    fee: Decimal
    fee_currency: str
    reconciled: bool = False


@dataclass(frozen=True)
class IbAccountSummary:
    """Account-level totals in one currency; a figure IB did not report is None, never 0.

    ``currency`` is "BASE" (the account's base currency) or an upper-case code.
    """

    account: str
    currency: str
    net_liquidation: Decimal | None
    gross_position_value: Decimal | None
    total_cash_value: Decimal | None


_ABSENT: Any = object()


def _tick_has_unset_number(tick: Any) -> bool:
    """True when a trade tick's price or size is unset, NaN, None, or the size is negative.

    Applies the subscribe_trades mixin's own rule (``decimal_or_none`` for the price,
    ``size_or_none`` for the size). A zero size and negative prices are NOT rejected here
    (see ``_is_no_last_trade``). A field that is absent or not a plain number (an opaque
    test double) is not judged, so such ticks pass through.
    """
    for name, convert in (("price", decimal_or_none), ("size", size_or_none)):
        value = getattr(tick, name, _ABSENT)
        plain = value is None or isinstance(value, int | float | Decimal)
        if plain and convert(value) is None:
            return True
    return False


def _is_no_last_trade(tick: Any, contract: Any, close: Any) -> bool:
    """Mirror of ib_async ``wrapper._isNoLastTrade`` (~1828-1845).

    A tick is IBKR's no-last-trade marker only when price == -1 and size == 0, and then
    either the contract's secType is not in {"IND", ""}, or a real close above 0 is known.
    Anything else (zero-size index values, zero-size ticks with a real price, negative
    prices) is a real tick. ``close`` is read defensively: absent, NaN or unset is no close.
    """
    price, size = getattr(tick, "price", None), getattr(tick, "size", None)
    if not (isinstance(price, int | float | Decimal) and isinstance(size, int | float | Decimal)):
        return False
    if price != -1 or size != 0:
        return False
    if getattr(contract, "secType", None) not in {"IND", ""}:
        return True
    close_value = decimal_or_none(close) if isinstance(close, int | float | Decimal) else None
    return close_value is not None and close_value > 0


_NON_TRADE_TICK_TYPES = frozenset({"TickByTickMidPoint", "TickByTickBidAsk"})


class _TradeVerdicts:
    """Per-reqId record of ib_async's own no-last-trade verdict for each AllLast tick.

    ib_async judges ``_isNoLastTrade`` per tick at ARRIVAL (against ``ticker.close`` then). Each
    verdict is keyed by the index at which the tick sits in the ``ticker.tickByTicks`` list it
    was appended to, so non-AllLast entries in the same list cannot shift the alignment.
    Readers only read; entries are dropped when the stream is unhooked.
    """

    def __init__(self, tracked: Callable[[int], bool]) -> None:
        self._tracked = tracked
        self._entries: dict[int, tuple[list[Any], dict[int, bool]]] = {}

    def is_tracked(self, req_id: int) -> bool:
        return self._tracked(req_id)

    def begin(self, req_id: int, ticks: list[Any]) -> dict[int, bool]:
        """Verdicts (index -> is-marker) for *ticks* (the list in place now), reset if new."""
        entry = self._entries.get(req_id)
        if entry is None or entry[0] is not ticks or not ticks:
            entry = (ticks, {})
            self._entries[req_id] = entry
        return entry[1]

    def verdicts_for(self, req_id: int | None, ticks: list[Any]) -> dict[int, bool]:
        """The verdicts recorded for exactly this *ticks* list, else an empty dict."""
        entry = self._entries.get(req_id) if req_id is not None else None
        return entry[1] if entry is not None and entry[0] is ticks else {}

    def discard(self, req_id: int) -> None:
        self._entries.pop(req_id, None)

    def entry(self, req_id: int | None) -> tuple[list[Any], dict[int, bool]] | None:
        """The (list, verdicts) record of *req_id*, to carry over to a replacement request."""
        return self._entries.get(req_id) if req_id is not None else None

    def adopt(self, req_id: int | None, entry: tuple[list[Any], dict[int, bool]] | None) -> None:
        """Re-key a carried *entry* under *req_id* while ib_async still holds the same list."""
        if req_id is not None and entry is not None:
            self._entries[req_id] = entry


def _install_trade_verdict_hook(wrapper: Any, store: _TradeVerdicts) -> None:
    """Wrap ``wrapper.tickByTickAllLast`` once so *store* sees ib_async's verdict per tick.

    Passive: ib_async's own ``_isNoLastTrade`` is called with the same arguments it will use
    and the original is always delegated to exactly once, unchanged. Idempotent per store.
    """
    current = wrapper.tickByTickAllLast
    if getattr(current, "_hb_store", None) is store:
        return
    original = getattr(current, "_hb_original", current)
    try:
        signature: inspect.Signature | None = inspect.signature(original)
    except (TypeError, ValueError):
        signature = None

    def hooked(*args: Any, **kwargs: Any) -> Any:
        ticks: list[Any] | None = None
        verdict = False
        before = 0
        req_id: Any = None
        try:
            # Positional calls (the hot path) are read directly. ``BoundArguments.args`` is the
            # call normalized to positional order, so a keyword or mixed call resolves the same.
            bound = (
                signature.bind(*args, **kwargs).args if kwargs and signature is not None else args
            )
            req_id = bound[0]
            ticker = wrapper._get_ticker(req_id) if store.is_tracked(req_id) else None  # noqa: SLF001
            if ticker is not None:
                ticks = ticker.tickByTicks
                before = len(ticks)
                verdict = bool(wrapper._isNoLastTrade(ticker, bound[3], bound[4]))  # noqa: SLF001
                store.begin(req_id, ticks)
        except Exception:
            ticks = None
            logger.debug("trade verdict bookkeeping failed for reqId %s", req_id, exc_info=True)
        result = original(*args, **kwargs)
        if ticks is not None:
            try:
                if ticks is wrapper._get_ticker(req_id).tickByTicks and len(ticks) == before + 1:  # noqa: SLF001
                    store.begin(req_id, ticks)[before] = verdict
            except Exception:
                logger.debug("trade verdict record failed for reqId %s", req_id, exc_info=True)
        return result

    hooked._hb_store = store  # type: ignore[attr-defined]  # noqa: SLF001
    hooked._hb_original = original  # type: ignore[attr-defined]  # noqa: SLF001
    wrapper.tickByTickAllLast = hooked


def _has_negative_cum_qty(fill: Any) -> bool:
    """True when the execution carries a negative ``cumQty`` (a corrupt row, #406).

    An unset cumQty is not negative; it is handled by the incomplete-row path.
    """
    cum = decimal_or_none(getattr(fill.execution, "cumQty", None))
    return cum is not None and cum < 0


def _fill_event(fill: Any, *, is_correction: bool, reconciled: bool) -> FillEvent:
    """Convert an ib_async Fill into a FillEvent (shared by the live path and get_fills)."""
    from market_connector.orders import TradeType  # noqa: PLC0415

    ex = fill.execution
    # An unset or impossible quantity is unknown (never a size): the caller drops the fill.
    shares = size_or_none(ex.shares)
    price = decimal_or_none(ex.price)
    cum_qty = decimal_or_none(ex.cumQty)
    if shares is None or price is None or cum_qty is None:
        unset = [
            name
            for name, value in (("shares", shares), ("price", price), ("cumQty", cum_qty))
            if value is None
        ]
        raise ValueError(f"execution {ex.execId} has unset {', '.join(unset)}")
    return FillEvent(
        exec_id=ex.execId,
        order_id=ex.orderId,
        perm_id=ex.permId,
        con_id=fill.contract.conId,
        symbol=fill.contract.symbol,
        side=TradeType.BUY if ex.side == "BOT" else TradeType.SELL,
        price=price,
        size=shares,
        cum_qty=cum_qty,
        time=effective_fill_time(ex.time, fill.time) or datetime.now(UTC),
        account=ex.acctNumber,
        is_correction=is_correction,
        reconciled=reconciled,
        order_ref=getattr(ex, "orderRef", "") or "",
    )


def _fill_report(fill: Any) -> Any:
    """The fill's commission report: ``commissionAndFeesReport`` (3.0), else ``commissionReport``.

    Checked by presence so 3.0's deprecated alias is never touched.
    """
    if hasattr(fill, "commissionAndFeesReport"):
        return fill.commissionAndFeesReport
    return getattr(fill, "commissionReport", None)


def _fee_event(fill: Any, report: Any, *, reconciled: bool) -> FeeEvent | None:
    """Convert a commission report into a FeeEvent; None when empty execId or unset commission."""
    if report is None or not report.execId:
        return None
    fee = decimal_or_none(
        report.commissionAndFees if hasattr(report, "commissionAndFees") else report.commission
    )
    if fee is None:
        return None
    return FeeEvent(
        exec_id=report.execId,
        order_id=fill.execution.orderId,
        fee=fee,
        fee_currency=report.currency,
        reconciled=reconciled,
    )


def _apply_order_options(
    order: Any, native_contract: Any, hb_order: HBOrder, options: IbOrderOptions | None
) -> None:
    """Validate auction/OPG settings and apply *options* to the converted IB *order* in place.

    Adaptive requires a SMART-routed STK contract and a MARKET or LIMIT order.
    Auction orders (``auction="close"`` -> MOC/LOC, or TIF ``OPG`` -> MOO/LOO) require
    an STK contract and a MARKET or LIMIT order, and exclude outside_rth, each other
    and Adaptive.

    Raises:
        ValueError: the options do not fit the contract or order type.
    """
    from market_connector.orders import OrderType, TimeInForce  # noqa: PLC0415

    auction = options.auction if options is not None else None
    is_opg = hb_order.time_in_force == TimeInForce.OPG
    if is_opg or auction is not None:
        label = "OPG time-in-force" if is_opg else f"auction={auction!r}"
        if is_opg and auction is not None:
            raise ValueError("OPG time-in-force and auction='close' are mutually exclusive")
        if native_contract.secType != "STK":
            raise ValueError(f"{label} requires secType STK, got {native_contract.secType!r}")
        if hb_order.order_type not in (OrderType.MARKET, OrderType.LIMIT):
            raise ValueError(
                f"{label} supports only MARKET and LIMIT orders, got {hb_order.order_type.name}"
            )
        if hb_order.outside_rth:
            raise ValueError(f"{label} cannot be combined with outside_rth")
        if options is not None and options.adaptive_priority is not None and auction is not None:
            raise ValueError("auction orders cannot be combined with the Adaptive algo")
        if auction == "close":
            order.orderType = "MOC" if hb_order.order_type == OrderType.MARKET else "LOC"

    if options is None or options.adaptive_priority is None:
        return

    from ib_async import TagValue  # noqa: PLC0415 — lazy, ib_async is optional

    if native_contract.secType != "STK":
        raise ValueError(f"Adaptive algo requires secType STK, got {native_contract.secType!r}")
    if native_contract.exchange != "SMART":
        raise ValueError(f"Adaptive algo requires exchange SMART, got {native_contract.exchange!r}")
    if hb_order.order_type not in (OrderType.MARKET, OrderType.LIMIT):
        raise ValueError(
            f"Adaptive algo supports only MARKET and LIMIT orders, got {hb_order.order_type.name}"
        )
    order.algoStrategy = "Adaptive"
    order.algoParams = [TagValue("adaptivePriority", options.adaptive_priority.value)]


def _ib_stop_trigger_price(hb_order: HBOrder) -> Decimal:
    """Return the IB ``auxPrice`` for a stop order's trigger, or raise UnsupportedOrderError."""
    trigger = hb_order.trigger
    if trigger is None:  # unreachable via HBOrder validation; guards model_construct bypass
        raise ValueError(f"{hb_order.order_type.name} order requires a trigger")
    if trigger.kind != TriggerKind.ABSOLUTE:
        raise UnsupportedOrderError(
            exchange="interactive_brokers",
            feature=f"trigger.kind={trigger.kind.name}",
            reason="IB STP/STP LMT only supports ABSOLUTE price triggers",
        )
    if trigger.reference != TriggerReference.LAST:
        raise UnsupportedOrderError(
            exchange="interactive_brokers",
            feature=f"trigger.reference={trigger.reference.name}",
            reason="IB STP/STP LMT only supports LAST price triggers",
        )
    return trigger.value


def _tag_orders(ib_orders: Sequence[Any], link_tags: Sequence[str] | None) -> None:
    """Set ``orderRef`` of each order to its link tag (positional); no tags leaves them as is."""
    if link_tags is None:
        return
    if len(link_tags) != len(ib_orders):
        raise ValueError(f"expected {len(ib_orders)} link tags, got {len(link_tags)}")
    for ib_order, tag in zip(ib_orders, link_tags, strict=True):
        ib_order.orderRef = tag


def _hb_to_ib_order(hb_order: HBOrder) -> Any:
    """Map an HBOrder to an ib_async Order.

    Supported types:
        MARKET: ``MKT`` order.
        LIMIT: ``LMT`` order at ``price``.
        STOP_LOSS: ``STP`` order triggered at ``trigger.value`` (``auxPrice``).
        STOP_LOSS_LIMIT: ``STP LMT`` order triggered at ``trigger.value`` (``auxPrice``)
            and placed at ``price`` (``lmtPrice``).

    Only ABSOLUTE/LAST triggers are expressible. LIMIT_MAKER (post-only)
    is rejected because IB has no post-only equivalent. Other types are unsupported.
    Trigger/type consistency is enforced by ``HBOrder`` at construction.

    Args:
        hb_order: Immutable order placement request with order_type, side,
            amount, optional price, optional trigger, time_in_force (-> ``tif``)
            and outside_rth (-> ``outsideRth``, set only when True).

    Returns:
        An ``ib_async.Order`` instance ready to pass to ``IB.placeOrder``.

    Raises:
        ValueError: When a required price is missing.
        UnsupportedOrderError: For LIMIT_MAKER, any other unsupported order type, or a
            trigger kind/reference IB STP cannot express.
    """
    from ib_async import Order  # noqa: PLC0415 — lazy, ib_async is optional

    from market_connector.orders import OrderType, TradeType  # noqa: PLC0415

    action = "BUY" if hb_order.side == TradeType.BUY else "SELL"

    if hb_order.order_type == OrderType.MARKET:
        market = Order(action=action, orderType="MKT", totalQuantity=_exact(hb_order.amount))
        # Explicit TIF is REQUIRED. Verified live 2026-12-03 (#157): with an empty TIF,
        # ib_async 3.0 / server 226 gets error 10052 "Invalid time in force: Empty" and the
        # order is rejected. On 2.1 / server 178 IB answered 10349 (preset DAY) and
        # ib_async logged the trade as Cancelled although it filled.
        market.tif = str(hb_order.time_in_force)
        if hb_order.outside_rth:
            market.outsideRth = True
        return market

    if hb_order.order_type == OrderType.LIMIT:
        if hb_order.price is None:
            raise ValueError("LIMIT order requires non-None price")
        limit = Order(
            action=action,
            orderType="LMT",
            totalQuantity=_exact(hb_order.amount),
            lmtPrice=_exact(hb_order.price),
        )
        limit.tif = str(hb_order.time_in_force)
        if hb_order.outside_rth:
            limit.outsideRth = True
        return limit

    if hb_order.order_type == OrderType.STOP_LOSS:
        stop = Order(
            action=action,
            orderType="STP",
            totalQuantity=_exact(hb_order.amount),
            auxPrice=_exact(_ib_stop_trigger_price(hb_order)),
        )
        stop.tif = str(hb_order.time_in_force)
        if hb_order.outside_rth:
            stop.outsideRth = True
        return stop

    if hb_order.order_type == OrderType.STOP_LOSS_LIMIT:
        if hb_order.price is None:
            raise ValueError("STOP_LOSS_LIMIT order requires non-None price")
        stop_limit = Order(
            action=action,
            orderType="STP LMT",
            totalQuantity=_exact(hb_order.amount),
            lmtPrice=_exact(hb_order.price),
            auxPrice=_exact(_ib_stop_trigger_price(hb_order)),
        )
        stop_limit.tif = str(hb_order.time_in_force)
        if hb_order.outside_rth:
            stop_limit.outsideRth = True
        return stop_limit

    if hb_order.order_type == OrderType.LIMIT_MAKER:
        raise UnsupportedOrderError(
            exchange="interactive_brokers",
            order_type="LIMIT_MAKER",
            reason="LIMIT_MAKER (post-only) is not supported by Interactive Brokers; "
            "place a LIMIT order instead",
        )

    raise UnsupportedOrderError(
        exchange="interactive_brokers",
        order_type=repr(hb_order.order_type),
        reason="order type is not supported by the IB transport",
    )


def _validate_bracket(
    entry: HBOrder, take_profit: HBOrder | None, stop_loss: HBOrder | None
) -> None:
    """Reject a malformed bracket with ValueError before anything reaches IB."""
    from market_connector.orders import OrderType  # noqa: PLC0415

    if take_profit is None and stop_loss is None:
        raise ValueError("a bracket needs at least one of take_profit or stop_loss")
    if entry.order_type not in (OrderType.MARKET, OrderType.LIMIT):
        raise ValueError(f"bracket entry must be MARKET or LIMIT, not {entry.order_type}")
    if take_profit is not None and take_profit.order_type != OrderType.LIMIT:
        raise ValueError(f"bracket take_profit must be LIMIT, not {take_profit.order_type}")
    if stop_loss is not None and stop_loss.order_type not in (
        OrderType.STOP_LOSS,
        OrderType.STOP_LOSS_LIMIT,
    ):
        raise ValueError(
            f"bracket stop_loss must be STOP_LOSS or STOP_LOSS_LIMIT, not {stop_loss.order_type}"
        )
    children = [o for o in (take_profit, stop_loss) if o is not None]
    if any(c.side == entry.side for c in children):
        raise ValueError("bracket children must be on the opposite side of the entry")
    if any(c.amount != entry.amount for c in children):
        raise ValueError("bracket children must have the same amount as the entry")


@dataclass(frozen=True)
class DepthBook:
    """Order-book state delivered to ``subscribe("depth")`` callbacks.

    Built from the transport's own book (raw ``ticker.domTicks`` applied with IB semantics),
    never from ib_async's ``domBids``/``domAsks``. Rows are Decimal ``(price, size)``, best first.
    """

    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]


@dataclass
class SubscriptionHandle:
    """Handle returned by IbGatewayTransport.subscribe(). Owns cleanup on close().

    ``error`` is set (and the handle closed) when IB fails the stream itself, e.g. error 101 or
    a hard permission code on a trades or depth stream; it stays None for caller-initiated closes.
    """

    channel: str
    contract: object
    _cleanup: Callable[[], None]
    _closed: bool = field(default=False, init=False)
    error: Exception | None = field(default=None, init=False)

    @property
    def closed(self) -> bool:
        """True once the handle was closed, by the caller or after a stream failure."""
        return self._closed

    def close(self) -> None:
        """Unregister event handler and cancel IB stream. Idempotent."""
        if not self._closed:
            self._closed = True
            self._cleanup()


@dataclass
class _ActiveSubscription:
    """Registry entry for one subscriber; the contract's shared stream feeds ``dispatch``."""

    event_key: str
    channel: str
    contract: Any
    dispatch: Callable[[Any], None]
    # Trades only: the wire identity of the stream feeding this subscriber.
    trades_key: Hashable | None = None


@dataclass
class _Stream:
    """A persistent per-contract IB stream (L1 reqMktData or shared reqMktDepth).

    ``hook`` is the ticker.updateEvent handler; it stays attached to the current
    ``ticker`` and moves to the new one on resubscribe. Depth streams also own
    the book (``bids``/``asks``), a user count and the idle-release timer.
    """

    contract: Any
    hook: Callable[[Any], None]
    ticker: Any = None
    waiters: list[asyncio.Future[None]] = field(default_factory=list)
    # Rows mirror IB's positions; None is a placeholder for a level with unset price or size.
    bids: list[tuple[Decimal, Decimal] | None] = field(default_factory=list)
    asks: list[tuple[Decimal, Decimal] | None] = field(default_factory=list)
    refs: int = 0
    idle: asyncio.TimerHandle | None = None
    # Depth only: fail callbacks of the subscriptions sharing this stream.
    subscribers: list[Callable[[Exception], None]] = field(default_factory=list)
    # IB reqId of the current ticker (keys the transport's reqId map) and the last SOFT
    # permission warning (code, text) IB sent against it.
    req_id: int | None = None
    # Trades only: the shared wire request this alias stream listens on.
    wire: _WireRecord | None = None
    permission_warning: tuple[int, str] | None = None
    # Terminal error (hard failure or disconnect); waits raise it instead of using stale rows.
    failure: Exception | None = None
    # Connection generation the current ticker was requested on (see IbGatewayTransport._gen).
    gen: int = 0
    # Bumped on every (re)request: a deferred re-request acts only if it is still the newest.
    epoch: int = 0
    # Registry key computed once at creation: a later change to the contract object (a native
    # conId rewrite) must never move the stream to another key, or its line would leak.
    key: Hashable = None

    def wake(self) -> None:
        """Wake every coroutine waiting for new data on this stream."""
        for fut in self.waiters:
            if not fut.done():
                fut.set_result(None)


@dataclass(eq=False)
class _WireRecord:
    """One live AllLast wire request, shared by every alias stream of an ib_async identity.

    It owns the current reqId (keying error routing and the recorded no-last-trade verdicts),
    the pooled ``ticker``, the single market-data line and the alias streams (``listeners``)
    whose hooks sit on that ticker.
    """

    key: Hashable
    contract: Any
    ticker: Any = None
    req_id: int | None = None
    listeners: list[_Stream] = field(default_factory=list)


def _published_levels(
    stream: _Stream,
) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
    """The stream's bid and ask levels without unset-level placeholders."""
    return (
        [level for level in stream.bids if level is not None],
        [level for level in stream.asks if level is not None],
    )


@dataclass
class _PnlFeed:
    """A live reqPnL / reqPnLSingle request shared by streams and snapshots.

    ``handler`` is hooked on pnlEvent / pnlSingleEvent for the feed's lifetime (it survives
    resubscribes); ``latest`` is the last converted value, ``waiters`` the snapshot futures
    awaiting the next one.
    """

    key: tuple[Any, ...]
    handler: Callable[[Any], None]
    refs: int = 0
    latest: Any = None
    callbacks: list[Callable[[Any], None]] = field(default_factory=list)
    waiters: list[asyncio.Future[Any]] = field(default_factory=list)


class IbGatewayTransport:
    """Connection wrapper around ib_async.IB.

    Stage 1 scope: connect/disconnect/is_connected.
    Stage 2 adds _handle_registry, _error_router, and wires errorEvent.
    Stage 3 adds subscribe() (reqMktData / reqMktDepth event routing), fanned
    out through a canonical :class:`event_bus.EventBus` instance instead of a
    bespoke closure-based dispatch (ADR 0001 Group D, issue #44). ib_async's
    own Event objects (``ticker.updateEvent`` etc.) remain the upstream
    trigger — that part is ib_async's API surface, not ours to replace — but
    the fan-out to the caller's callback is bridged through the bus.
    """

    def _install_verdict_hook(self, wrapper: Any) -> None:
        """Hook ib_async's per-tick verdict; warn once when its private API is unavailable."""
        if wrapper is not None:
            try:
                hook_points = (
                    getattr(wrapper, name)
                    for name in ("_isNoLastTrade", "tickByTickAllLast", "_get_ticker")
                )
                if all(callable(point) for point in hook_points):
                    _install_trade_verdict_hook(wrapper, self._trade_verdicts)
                    return
            except Exception:
                logger.debug("trade verdict hook install failed", exc_info=True)
        logger.warning(
            "ib_async wrapper lacks tickByTickAllLast/_isNoLastTrade/_get_ticker hook points; "
            "trade marker verdicts fall back to batch-close classification"
        )

    def __init__(self, spec: IbConnectionSpec, *, pacer: IbPacer | None = None) -> None:
        if IB is None:
            raise ImportError(
                "ib_async is required for IbGatewayTransport. "
                "Install with: pixi add --feature interactive-brokers ib_async"
            )
        self._spec = spec
        self._ib = IB()
        self._trade_verdicts = _TradeVerdicts(lambda req_id: req_id in self._trades_by_req_id)
        wrapper = getattr(self._ib, "wrapper", None)
        self._install_verdict_hook(wrapper)
        # Resolved on connect: the configured account, else the single managed one.
        self._account: str | None = spec.account_id
        # Negotiated at every (re)connect; kept across disconnects.
        self._server_info: IbServerInfo | None = None
        self._handle_registry: dict[int, OrderHandle] = {}
        # Live PnL requests, one refcounted feed per (account, "") / (account, "", con_id);
        # streams and snapshots on the same key share it.
        self._pnl_feeds: dict[tuple[Any, ...], _PnlFeed] = {}
        self.pacer: IbPacer = pacer if pacer is not None else IbPacer()
        self._error_router = _ErrorRouter(
            market_data_type=spec.resolved_market_data_type,
            on_pacing_violation=self.pacer.report_pacing_violation,
        )
        self._first_status_timeout: float = 30.0
        # Execution reconcile: total attempts (incl. the first) and base delay, doubled per retry.
        self._reconcile_max_attempts: int = 3
        self._reconcile_backoff_s: float = 1.0
        self._event_bus = EventBus(name="ib-ws")
        self._subscribe_seq: int = 0
        self._subscriptions: dict[str, _ActiveSubscription] = {}
        # Persistent per-contract streams: one L1 ticker and one shared depth stream each.
        self._l1_streams: dict[Hashable, _Stream] = {}
        self._depth_streams: dict[Hashable, _Stream] = {}
        # IB reqId -> (stream, is_depth) for the streams' current requests; errors route by it.
        self._gen = 0  # connection generation: bumped on every disconnect
        # One ib_async subscription can back several stream records (contract aliases).
        self._stream_by_req_id: dict[int, list[tuple[_Stream, bool]]] = {}
        # Trades: one alias stream per subscribed contract, listening on one shared wire record
        # per ib_async request identity; errors and verdicts route by the record's current reqId.
        self._trades_streams: dict[Hashable, _Stream] = {}
        self._wires: dict[Hashable, _WireRecord] = {}
        self._trades_by_req_id: dict[int, _WireRecord] = {}
        # While a failure fans out: user on_error calls queued until every handle is failed.
        self._error_queue: list[Callable[[], None]] | None = None
        # resubscribe_all reentrancy: running flag, and a queued follow-up pass (cancel_old).
        self._resubscribing: bool = False
        self._resubscribe_again: bool | None = None
        self._resubscribe_deferred: asyncio.Handle | None = None
        self._deferred_left = 0
        # IB-side market-data streams held (L1, depth, trades), capped by spec.market_data_lines.
        self._md_lines: int = 0
        # Fill de-duplication: execId base (final ".NN" removed) -> last full execId.
        self._seen_fills: OrderedDict[str, str] = OrderedDict()
        self._seen_fees: OrderedDict[str, None] = OrderedDict()
        # str(orderId) -> permId for this client's orders, recorded while open (#250). Completed
        # orders carry orderId=0/clientId=0, so only the permId can find them. In-process only.
        self._perm_ids: OrderedDict[str, int] = OrderedDict()
        # Highest Execution.cumQty seen per "p:<permId>" / "r:<orderRef>" (#326), bounded.
        self._observed_cum: OrderedDict[str, Decimal] = OrderedDict()
        # This process's link-tagged ib Order objects by orderId (#249); the orderRef is the tag
        # and permId is updated in place, so replays (orderId 0) match by permId.
        self._tagged_orders: OrderedDict[str, Any] = OrderedDict()
        # Reconnect supervisor state.
        self._handlers_attached: bool = False
        self._closing: bool = False
        self._connecting: bool = False
        self._supervisor: asyncio.Task[None] | None = None
        # patchable in tests; resolves asyncio.sleep at call time so patching it also works
        self._sleep: Callable[[float], Awaitable[None]] = lambda delay: asyncio.sleep(delay)
        self._error_router._connection_listeners.append(self._on_router_connection)
        self._error_router._data_lost_listeners.append(self._on_data_lost)
        self._error_router._farm_listeners.append(self._on_farm_status)
        self._error_router._depth_reset_listeners.append(self._clear_depth_books)
        self._error_router._stream_error_listeners.append(self._on_stream_error)

    @property
    def is_connected(self) -> bool:
        return bool(self._ib.isConnected())

    @property
    def market_data_lines_in_use(self) -> int:
        """Market-data lines (L1, depth and trades streams) this transport currently holds."""
        return self._md_lines

    def _require_free_line(self) -> None:
        """Fail fast, before any IB request, when every market-data line is taken."""
        cap = self._spec.market_data_lines
        if self._md_lines >= cap:
            raise MarketDataLinesExhaustedError(
                _MAX_TICKERS_CODE,
                f"all {cap} market-data lines (IbConnectionSpec.market_data_lines) are in use",
            )

    def _take_line(self) -> None:
        """Count one more held line; warn when usage crosses 80% of the cap."""
        cap = self._spec.market_data_lines
        self._md_lines += 1
        if self._md_lines * 5 >= cap * 4 > (self._md_lines - 1) * 5:
            logger.warning("IB market-data lines at %d of %d (80%% reached)", self._md_lines, cap)

    def _release_line(self) -> None:
        self._md_lines -= 1

    @property
    def account(self) -> str | None:
        """Account orders, balances and positions are scoped to; None until one is known."""
        return self._account

    @property
    def server_info(self) -> IbServerInfo | None:
        """Server version from the latest successful (re)connect; None before the first."""
        return self._server_info

    async def connect(self) -> None:
        """Connect to IB Gateway, retrying timeouts a bounded number of times.

        Auth is handled by Gateway externally (interactive 2FA login at Gateway
        startup); this just opens the socket. ``spec.connect_timeout`` is passed
        to ib_async and bounds the handshake and each startup sync request.

        Retried: builtin ``TimeoutError`` and ib_async's sync-request failure
        (``ConnectionError`` whose first arg is a list, e.g.
        ``ConnectionError(["executions request timed out"])``). Anything else
        (refused connection, ``IbAccountConfigError``, ...) is raised at once.
        Up to ``spec.connect_attempts`` tries are made with exponential backoff
        from ``reconnect_initial_delay``, capped at ``reconnect_max_delay``; the
        last error is raised when all fail. On failure no handlers stay attached
        and no state is published.

        The reconnect supervisor only covers drops of an established session; a
        failed initial attempt never starts it. Known limit: ib_async surfaces a
        client-id clash (IB error 326) as a ``TimeoutError``, so it is retried up
        to ``connect_attempts`` times before being raised.
        """
        self._closing = False
        self._connecting = True
        try:
            delay = self._spec.reconnect_initial_delay
            for attempt in range(1, self._spec.connect_attempts + 1):
                try:
                    await self._connect_once()
                except Exception as exc:
                    if not _is_retryable_connect_error(exc) or (
                        attempt >= self._spec.connect_attempts
                    ):
                        raise
                    logger.warning(
                        "IB connect attempt %d/%d failed (retry in %.1fs): %r",
                        attempt,
                        self._spec.connect_attempts,
                        delay,
                        exc,
                    )
                    await self._sleep(delay)
                    delay = min(delay * 2, self._spec.reconnect_max_delay)
                else:
                    break
        finally:
            self._connecting = False
        self._publish_state("connected")

    async def _connect_once(self, *, keep_handlers: bool = False) -> None:
        """Run the connect sequence (used by connect() and the supervisor).

        Handlers are attached only after connectAsync returns, and only once
        across reconnects. A failed first attempt detaches them; the reconnect
        supervisor passes ``keep_handlers`` so every later drop still runs
        ``_on_disconnected`` (generation bump, stream invalidation).
        """
        if self._spec.pace_api:
            self._ib.client.setConnectOptions("+PACEAPI")
        await self._open_socket()
        self._capture_server_info()
        self._resolve_account()
        try:
            self._attach_handlers()
            self._apply_market_data_type()
            await self._reconcile_executions()
            if not self._ib.isConnected():
                # The socket dropped during reconcile (e.g. in its backoff). The active
                # supervisor/connect loop swallowed the disconnect event, so fail this
                # attempt and let that loop retry rather than report a dead socket as up.
                raise ConnectionError("IB socket dropped during execution reconcile")
            await self._sync_all_open_orders()
            if not self._ib.isConnected():
                raise ConnectionError("IB socket dropped during open-orders sync")
        except BaseException:
            if not keep_handlers:
                self._detach_handlers()
            raise
        self._error_router.set_connected(True)

    async def _open_socket(self) -> None:
        """connectAsync, turning a version refusal into IbVersionIncompatibleError.

        ib_async reports a client/server version refusal only via ``client.apiError``
        and then times out; capture the message for the duration of this attempt.
        """
        client = self._ib.client
        last_message: list[str] = []

        def on_api_error(message: object) -> None:
            last_message.append(str(message))

        client.apiError += on_api_error
        try:
            await self._ib.connectAsync(
                host=self._spec.host,
                port=self._spec.port,
                clientId=self._spec.client_id,
                readonly=self._spec.readonly,
                account=self._spec.account_id or "",
                timeout=self._spec.connect_timeout,
                raiseSyncErrors=True,
            )
        except Exception as exc:
            if _is_order_sync_timeout(exc):
                raise IbReadOnlyApiError(
                    "IB Gateway did not answer the startup order sync; it is likely "
                    "configured with READ_ONLY_API=yes. Disable READ_ONLY_API or connect "
                    "with IbConnectionSpec(readonly=True)."
                ) from exc
            # ib_async 3.1 reports an old Gateway as "... is older than N ..."; older
            # ib_async releases used "version must be". Both are non-retryable refusals.
            refused = [m for m in last_message if _is_version_refusal(m)]
            if not refused:
                raise
            refusal = refused[-1]
            low = getattr(client, "MinClientVersion", "?")
            high = getattr(client, "MaxClientVersion", "?")
            raise IbVersionIncompatibleError(
                f"IB refused the connection: {refusal}. "
                f"ib_async speaks client versions {low}..{high}; see #59"
            ) from exc
        finally:
            client.apiError -= on_api_error

    def _capture_server_info(self) -> None:
        """Record the negotiated server version and log it (one line per connect)."""
        client = self._ib.client
        server_version = client.serverVersion()
        if not isinstance(server_version, int) or isinstance(server_version, bool):
            return
        max_version = getattr(client, "MaxClientVersion", None)
        if not isinstance(max_version, int) or isinstance(max_version, bool):
            max_version = None
        self._server_info = IbServerInfo(server_version, max_version)
        logger.info(
            "IB connected: server version %d (ib_async max client version %s)",
            server_version,
            max_version,
        )

    def _resolve_account(self) -> None:
        """Pick the account to trade on from IB's managed list, or reject the configuration.

        Disconnects before raising so a misconfigured session never stays open.
        """
        accounts = list(self._ib.managedAccounts())
        configured = self._spec.account_id
        if configured is None and len(accounts) > 1:
            self._ib.disconnect()
            raise IbAccountConfigError(
                f"IB manages several accounts ({', '.join(accounts)}); "
                "set IbConnectionSpec.account_id to choose one"
            )
        if configured is not None and accounts and configured not in accounts:
            self._ib.disconnect()
            raise IbAccountConfigError(
                f"IbConnectionSpec.account_id {configured!r} is not managed by this login; "
                f"available accounts: {', '.join(accounts)}"
            )
        self._account = configured or (accounts[0] if accounts else None)

    def _attach_handlers(self) -> None:
        if self._handlers_attached:
            return
        self._ib.errorEvent += self._error_router.on_error
        self._ib.disconnectedEvent += self._on_disconnected
        self._ib.execDetailsEvent += self._on_exec_details
        self._ib.commissionReportEvent += self._on_commission_report
        self._ib.openOrderEvent += self._record_perm_id
        self._ib.orderStatusEvent += self._record_perm_id
        self._handlers_attached = True

    def _detach_handlers(self) -> None:
        if not self._handlers_attached:
            return
        self._ib.errorEvent -= self._error_router.on_error
        self._ib.disconnectedEvent -= self._on_disconnected
        self._ib.execDetailsEvent -= self._on_exec_details
        self._ib.commissionReportEvent -= self._on_commission_report
        self._ib.openOrderEvent -= self._record_perm_id
        self._ib.orderStatusEvent -= self._record_perm_id
        self._handlers_attached = False

    @staticmethod
    def _remember(
        seen: OrderedDict[str, Any], key: str, value: Any, cap: int | None = None
    ) -> None:
        """Record *key* as the newest entry, evicting the oldest beyond *cap*."""
        limit = _MAX_TRACKED_EXECUTIONS if cap is None else cap
        seen[key] = value
        seen.move_to_end(key)
        while len(seen) > limit:
            seen.popitem(last=False)

    def _record_perm_id(self, trade: Any) -> None:
        """openOrderEvent/orderStatusEvent handler: remember this client's orderId -> permId."""
        order = trade.order
        if order.clientId == self._spec.client_id and order.permId:
            self._remember(self._perm_ids, str(order.orderId), order.permId, _MAX_TRACKED_PERM_IDS)

    def leg_tag_for(self, event: FillEvent) -> str | None:
        """Link tag of the order behind *event* (#249), or ``None`` for an untagged order.

        Order: the execution's own ``orderRef``; else the tag recorded at placement for its
        orderId; else the tag of the in-process order whose recorded permId matches.
        """
        if event.order_ref:
            return event.order_ref
        order = self._tagged_orders.get(str(event.order_id)) if event.order_id else None
        if order is None and event.perm_id:
            # ib_async fills permId into the placed Order object in place once IB assigns it.
            order = next(
                (o for o in self._tagged_orders.values() if o.permId == event.perm_id), None
            )
        return order.orderRef if order is not None else None

    def _observe_cum_qty(self, fill: Any) -> None:
        """Keep the highest ``Execution.cumQty`` per permId and per orderRef (#326)."""
        ex = fill.execution
        cum = decimal_or_none(getattr(ex, "cumQty", None))
        if cum is None:
            return
        keys = []
        if getattr(ex, "permId", 0):
            keys.append(f"p:{ex.permId}")
        if getattr(ex, "orderRef", ""):
            keys.append(f"r:{ex.orderRef}")
        order_id = getattr(ex, "orderId", 0)
        if order_id and getattr(ex, "clientId", None) == self._spec.client_id:
            keys.append(f"o:{order_id}")
        for key in keys:
            prior = self._observed_cum.get(key)
            if prior is None or cum > prior:
                self._remember(self._observed_cum, key, cum, _MAX_TRACKED_PERM_IDS)

    def observed_cum_qty(
        self, perm_id: int | None, order_ref: str | None, order_id: int | None = None
    ) -> Decimal | None:
        """Highest execution cumQty observed for an order (#326).

        A truthy permId is authoritative: only its record is used (a shared orderRef must
        not attribute another order's fills). Without a permId, fall back to the orderRef;
        without that too, to this client's non-zero orderId (completed orders report 0).
        """
        if perm_id:
            return self._observed_cum.get(f"p:{perm_id}")
        if order_ref:
            return self._observed_cum.get(f"r:{order_ref}")
        if order_id:
            return self._observed_cum.get(f"o:{order_id}")
        return None

    def perm_id_for(self, client_order_id: str) -> int | None:
        """The permId recorded for ``client_order_id`` while it was open, else ``None``."""
        return self._perm_ids.get(client_order_id)

    def _on_exec_details(self, _trade: Any, fill: Any) -> None:
        """IB.execDetailsEvent handler: publish the live fill immediately."""
        self._ingest_fill(fill, reconciled=False)

    def _on_commission_report(self, _trade: Any, fill: Any, report: Any) -> None:
        """IB.commissionReportEvent handler: publish the fee when it arrives."""
        self._ingest_fee(fill, report, reconciled=False)

    def _ingest_fill(self, fill: Any, *, reconciled: bool) -> bool:
        """Publish *fill* unless already seen; returns True when published.

        IB re-sends executions. Grouping and revisions come from :func:`parse_exec_id`:
        an equal revision is a duplicate, a lower one is stale, a higher one is a
        correction published with ``is_correction=True``. A non-numeric suffix is its
        own group, so distinct ids never collapse into one. An execution with a negative
        cumQty is dropped before it is observed or marked seen.
        """
        if _has_negative_cum_qty(fill):
            logger.warning("dropping execution %s with negative cumQty", fill.execution.execId)
            return False
        self._observe_cum_qty(fill)
        exec_id: str = fill.execution.execId
        base, revision = parse_exec_id(exec_id)
        last = self._seen_fills.get(base)
        if last is not None and revision <= parse_exec_id(last)[1]:
            return False
        try:
            event = _fill_event(fill, is_correction=last is not None, reconciled=reconciled)
        except ValueError:
            # Left unseen, but ib_async 3.1 keeps the first payload per execId (wrapper.py
            # 1409-1413), so only a new connection can deliver the complete copy.
            logger.warning(
                "dropping incomplete execution %s; a reconnect is needed to recover it "
                "(ib_async keeps the first payload per execId)",
                exec_id,
            )
            return False
        self._remember(self._seen_fills, base, exec_id)
        self._event_bus.publish(FILL_TOPIC, event)
        return True

    def _ingest_fee(self, fill: Any, report: Any, *, reconciled: bool) -> bool:
        """Publish the fee in *report* unless its execId is empty, unset or already seen.

        The fee of a fill dropped as invalid (negative cumQty) is not published.
        """
        exec_id: str = report.execId
        if not exec_id or exec_id in self._seen_fees or _has_negative_cum_qty(fill):
            return False
        event = _fee_event(fill, report, reconciled=reconciled)
        if event is None:
            return False
        self._remember(self._seen_fees, exec_id, None)
        self._event_bus.publish(FEE_TOPIC, event)
        return True

    async def _reconcile_executions(self) -> None:
        """Recover executions missed while disconnected, via reqExecutionsAsync.

        Runs after every successful (re)connect. Fills and fees go through the
        same de-duplication as the live stream, flagged ``reconciled=True``,
        so anything already seen live is not re-emitted. Failure is logged and
        never fails the connect. A failed attempt is retried with exponential
        backoff up to ``_reconcile_max_attempts`` total attempts, then abandoned.
        """
        attempts = max(1, self._reconcile_max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                await self._reconcile_once()
            except ImportError as exc:
                logger.warning(
                    "IB execution reconcile unavailable (module missing), giving up: %r", exc
                )
                return
            except Exception as exc:
                if attempt >= attempts:
                    logger.warning(
                        "IB execution reconcile failed after %d attempts, giving up: %r",
                        attempts,
                        exc,
                    )
                    return
                delay = self._reconcile_backoff_s * 2 ** (attempt - 1)
                logger.warning(
                    "IB execution reconcile attempt %d/%d failed: %r; retrying in %.1fs",
                    attempt,
                    attempts,
                    exc,
                    delay,
                )
                await self._sleep(delay)
            else:
                return

    async def _reconcile_once(self) -> None:
        """One reqExecutionsAsync pass; ingests fills and fees, raises on failure."""
        from ib_async import ExecutionFilter  # noqa: PLC0415 — lazy, ib_async is optional

        fills = await self._ib.reqExecutionsAsync(
            ExecutionFilter(clientId=self._spec.client_id, acctCode=self._spec.account_id or "")
        )
        # Known ib_async 3.1 limit (H5): ib_async emits no commissionReportEvent for fills seen
        # only via reqExecutions. A late commission for such a fill updates ib_async's cache
        # silently, so fee subscribers do not receive it.
        for fill in fills:
            self._ingest_fill(fill, reconciled=True)
            report = _fill_report(fill)
            if report is not None:
                self._ingest_fee(fill, report, reconciled=True)

    async def _sync_all_open_orders(self) -> None:
        """Pull open orders of all API clients via reqAllOpenOrdersAsync.

        Runs after every successful (re)connect when ``fetch_all_open_orders``
        is set. Failure is logged and never fails the connect.
        """
        if self._spec.readonly or not self._spec.fetch_all_open_orders:
            return
        try:
            await self._ib.reqAllOpenOrdersAsync()
        except Exception as exc:
            logger.warning("IB all-open-orders sync failed: %s", exc)

    def managed_accounts(self) -> list[str]:
        """Return the accounts the Gateway session is logged into, as IB reports them.

        Returns a copy. Raises ConnectionLostError when not connected and
        ManagedAccountsUnavailableError when IB reports none.
        """
        self._require_connected()
        accounts = list(self._ib.managedAccounts())
        if not accounts:
            raise ManagedAccountsUnavailableError("IB reported no managed accounts")
        return accounts

    async def sync_open_orders(self, timeout: float) -> None:
        """Refresh ib_async's open-order cache from ALL API clients and manual TWS orders.

        Afterwards open_orders()/get_open_orders() include other clients' orders
        (owned=False) and manual TWS orders (manual=True). Other clients' orders are a
        snapshot: IB does not live-update them after the sync. cancel_all() still only
        cancels this client's own orders. Unlike the connect-time sync, this raises
        instead of logging: OpenOrdersSyncTimeoutError after *timeout* seconds,
        OpenOrdersSyncError on any other failure. Raises ValueError for a non-positive
        timeout, IbReadOnlyModeError when readonly=True and ConnectionLostError when
        not connected; IB is not awaited when a guard fails.
        """
        if timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout}")
        self._require_writable("sync_open_orders")
        self._require_connected()
        try:
            await asyncio.wait_for(self._ib.reqAllOpenOrdersAsync(), timeout)
        except TimeoutError as exc:
            raise OpenOrdersSyncTimeoutError(
                f"all-open-orders sync timed out after {timeout}s"
            ) from exc
        except IbError:
            raise
        except Exception as exc:
            raise OpenOrdersSyncError(f"all-open-orders sync failed: {exc}") from exc

    def _publish_state(self, state: str, code: int | None = None, message: str = "") -> None:
        """Publish a ConnectionStateEvent on the connection topic."""
        self._event_bus.publish(CONNECTION_TOPIC, ConnectionStateEvent(state, code, message))

    def _on_router_connection(self, is_up: bool) -> None:
        """Mirror IB-originated 1100/1101/1102 connectivity codes onto the bus."""
        self._publish_state("connected" if is_up else "disconnected")

    def _on_data_lost(self, code: int, msg: str) -> None:
        """1101: socket is fine but IB dropped our streams — re-request them."""
        self._publish_state("data_lost", code, msg)
        self.resubscribe_all(cancel_old=True)

    def _on_disconnected(self, *_args: Any) -> None:
        """disconnectedEvent handler: start the reconnect supervisor unless we caused it."""
        if self._closing or self._connecting:
            return  # a failed initial attempt fires this; connect() owns its retries
        supervising = self._supervisor is not None and not self._supervisor.done()
        self._error_router.set_connected(False)
        lost = ConnectionLostError(1100, "socket disconnected")
        self._error_router._fail_all_pending(lost)
        self._gen += 1  # every stream requested so far is now stale
        self._stream_by_req_id.clear()  # reqIds restart on reconnect and would collide
        for stream in (*self._l1_streams.values(), *self._depth_streams.values()):
            stream.failure = lost  # cleared when reconnect re-subscribes the stream
            stream.bids.clear()
            stream.asks.clear()
            stream.permission_warning = None
            self._unhook_persistent(stream)  # the dead ticker (its reqId is gone) feeds nothing
            stream.wake()  # woken; _wait_for raises a fresh copy of the failure
        if supervising:
            return  # failed attempts also fire this; never run two supervisors
        self._publish_state("disconnected")
        self._supervisor = asyncio.get_running_loop().create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        """Reconnect with exponential backoff until success or cancellation."""
        delay = self._spec.reconnect_initial_delay
        while True:
            await self._sleep(delay)
            self._publish_state("reconnecting")
            try:
                await self._connect_once(keep_handlers=True)
            except IbAccountConfigError as exc:
                # Retrying cannot fix a configuration error: stop and report disconnected.
                logger.error("IB reconnect aborted, account configuration invalid: %s", exc)
                self._publish_state("disconnected", message=str(exc))
                return
            except IbVersionIncompatibleError as exc:
                logger.error("IB reconnect aborted, version incompatible: %s", exc)
                self._publish_state("disconnected", message=str(exc))
                return
            except Exception as exc:
                logger.warning("IB reconnect attempt failed (next delay %.1fs): %r", delay, exc)
                delay = min(delay * 2, self._spec.reconnect_max_delay)
                continue
            # A full reconnect drops every old stream server-side: re-request, no cancel.
            gen = self._gen
            self.resubscribe_all(cancel_old=False)
            if self._gen != gen or not self._ib.isConnected():
                # Another drop landed during the replay (its handler yielded to this
                # supervisor): never publish 'connected' on a dead socket, retry instead.
                continue
            break
        self._publish_state("connected")

    def _apply_market_data_type(self) -> None:
        """Send the configured market data type to IB.

        Must run after every successful (re)connect, since IB resets it per
        session; a reconnect supervisor should call this too.
        """
        self._ib.reqMarketDataType(self._spec.resolved_market_data_type)

    async def disconnect(self) -> None:
        """Stop the supervisor, detach handlers and close the socket."""
        self._closing = True
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is not None and not supervisor.done():
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await supervisor
        self._release_all_streams()
        self._detach_handlers()
        self._error_router.set_connected(False)
        self._ib.disconnect()

    async def get_balance(self, currency: str) -> Decimal:
        """Return the balance of *currency* for the resolved account; 0 when IB reports none.

        Hybrid rule: IB reports AvailableFunds only in the account's base currency,
        so use it when present and fall back to TotalCashValue (reported per currency).
        """
        rows = self._ib.accountValues(self.account or "")
        wanted = currency.upper()
        by_tag: dict[str, str] = {}
        for row in rows:
            if self.account is not None and row.account != self.account:
                continue
            if getattr(row, "modelCode", ""):
                continue
            if row.currency.upper() == wanted and row.tag in ("AvailableFunds", "TotalCashValue"):
                by_tag[row.tag] = row.value
        for tag in ("AvailableFunds", "TotalCashValue"):
            value = decimal_from_str_or_none(by_tag.get(tag))
            if value is not None:
                return value
        return Decimal("0")

    async def get_account_summary(self, currency: str | None = None) -> IbAccountSummary:
        """Return NetLiquidation, GrossPositionValue and TotalCashValue in *currency*.

        *currency* None means "BASE" (the account's base currency); a named code is
        upper-cased. A tag IB did not report, or reported unset, is None.
        """
        wanted = "BASE" if currency is None else currency.upper()
        values: dict[str, Decimal | None] = {}
        for row in self._ib.accountValues(self.account or ""):
            if self.account is not None and row.account != self.account:
                continue
            if row.currency.upper() == wanted and row.tag in _SUMMARY_TAGS:
                values[row.tag] = decimal_from_str_or_none(row.value)
        return IbAccountSummary(
            account=self.account or "",
            currency=wanted,
            net_liquidation=values.get("NetLiquidation"),
            gross_position_value=values.get("GrossPositionValue"),
            total_cash_value=values.get("TotalCashValue"),
        )

    async def get_fills(self, since: datetime) -> list[tuple[FillEvent, FeeEvent | None]]:
        """Return executions at or after *since* with their fees, oldest first.

        *since* must be timezone-aware (ValueError otherwise). IB returns
        executions for roughly the last 7 days (current day only on some
        setups), so an earlier *since* returns fewer fills. The fee is None
        when the fill's commission report has not arrived yet or carries no
        commission. Revisions of one execution (see :func:`parse_exec_id`) collapse to the
        highest revision (complete payload preferred at equal revision); a base whose winning
        revision is incomplete or has a negative cumQty (invalid) is omitted. Does not
        publish to the fill/fee topics and does not affect live de-duplication.
        """
        from ib_async import ExecutionFilter  # noqa: PLC0415 — lazy, ib_async is optional

        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware (tz-aware datetime required)")
        self._require_connected()
        stamp = since.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S")
        fills = await self._ib.reqExecutionsAsync(
            ExecutionFilter(clientId=self._spec.client_id, acctCode=self.account or "", time=stamp)
        )
        # A negative-cumQty row is corrupt: never observed; invalid in the dedup below.
        for fill in fills:
            if not _has_negative_cum_qty(fill):
                self._observe_cum_qty(fill)
        # Order by broker execution time, then receipt time (``fill.time``), then arrival. A cached
        # live fill's receipt time is local and must not order it ahead of earlier executions. A
        # time that is unset or the IB epoch is unknown and sorts after every dated execution.
        # One fill per execution base id, decided revision-first across ALL rows: the highest
        # revision wins; at an equal revision the complete payload is preferred. If the winning
        # revision is invalid (incomplete or negative cumQty) the base is omitted entirely (a
        # superseded revision is never used as a fallback).
        best: dict[
            str,
            tuple[int, tuple[datetime | None, datetime, int, FillEvent, FeeEvent | None] | None],
        ]
        best = {}
        for index, fill in enumerate(fills):
            base, revision = parse_exec_id(fill.execution.execId)
            row: tuple[datetime | None, datetime, int, FillEvent, FeeEvent | None] | None
            try:
                if _has_negative_cum_qty(fill):
                    raise ValueError("negative cumQty")  # noqa: TRY301
                event = _fill_event(fill, is_correction=False, reconciled=False)
            except ValueError:
                logger.warning("invalid execution %s", fill.execution.execId)
                row = None
            else:
                fee = _fee_event(fill, _fill_report(fill), reconciled=False)
                receipt = effective_fill_time(fill.time, None) or _IB_EPOCH
                row = (
                    effective_fill_time(fill.execution.time, fill.time),
                    receipt,
                    index,
                    event,
                    fee,
                )
            held = best.get(base)
            if (
                held is None
                or revision > held[0]
                or (revision == held[0] and held[1] is None and row is not None)
            ):
                best[base] = (revision, row)
        rows = [row for _, row in best.values() if row is not None]
        rows.sort(key=lambda row: (row[0] is None, row[0] or _IB_EPOCH, row[1], row[2]))
        return [(event, fee) for *_, event, fee in rows]

    async def get_positions(self) -> list[IbPosition]:
        """Return the open positions of the resolved account (all managed accounts if unset).

        A position whose quantity IB did not report is skipped; an unset average cost is None.
        """
        from market_connector.exchanges.interactive_brokers.positions import (  # noqa: PLC0415
            IbPosition,
        )

        positions: list[IbPosition] = []
        for pos in self._ib.positions(self.account or ""):
            quantity = decimal_or_none(pos.position)
            if quantity is None:
                continue
            positions.append(
                IbPosition(
                    account=pos.account,
                    symbol=pos.contract.symbol,
                    sec_type=pos.contract.secType,
                    con_id=pos.contract.conId,
                    exchange=pos.contract.exchange or pos.contract.primaryExchange,
                    currency=pos.contract.currency,
                    quantity=quantity,
                    avg_cost=decimal_or_none(pos.avgCost),
                )
            )
        return positions

    async def request(self, method: str, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(
            "IbGatewayTransport does not implement request(); "
            "use typed methods on IbGatewayTransport directly"
        )

    async def match_symbols(self, pattern: str) -> list[Any]:
        """Return IB ContractDescriptions matching pattern (reqMatchingSymbols); [] if none."""
        await self.pacer.matching_symbols()
        return await self._ib.reqMatchingSymbolsAsync(pattern) or []

    async def _resolve_via_ib(self, ref: InstrumentRef) -> list:
        """Call ib_async.reqContractDetailsAsync with a Contract template built from ref.

        Returns the raw list of ContractDetails objects. Ambiguity checking and
        ResolvedContract construction live in IbContractResolver; this method is
        a thin I/O wrapper.
        """
        from ib_async import Contract  # noqa: PLC0415 — lazy, ib_async is optional

        from market_connector.contracts.instrument import InstrumentType  # noqa: PLC0415
        from market_connector.exchanges.interactive_brokers.contract_resolver import (  # noqa: PLC0415
            _INSTRUMENT_TYPE_TO_DEFAULT_EXCHANGE,
            _INSTRUMENT_TYPE_TO_SECTYPE,
        )

        hint = getattr(ref, "exchange_hint", None)
        if ref.con_id is not None:
            # conId is unique on its own; extra fields would only risk a mismatch.
            template = Contract(conId=ref.con_id, exchange=hint or "SMART")
            return await self._ib.reqContractDetailsAsync(template)

        if hint is None and ref.instrument_type is InstrumentType.FUTURE:
            raise ValueError(
                f"{ref.symbol}: an exchange is required for futures (no exchange_hint or con_id)"
            )
        exchange = hint or _INSTRUMENT_TYPE_TO_DEFAULT_EXCHANGE.get(ref.instrument_type, "SMART")

        fields: dict[str, Any] = {
            "symbol": ref.symbol,
            "secType": _INSTRUMENT_TYPE_TO_SECTYPE.get(ref.instrument_type, "STK"),
            "currency": ref.quote_currency or "USD",
            "exchange": exchange,
        }
        if ref.primary_exchange:
            fields["primaryExchange"] = ref.primary_exchange
        if ref.contract_month:
            fields["lastTradeDateOrContractMonth"] = ref.contract_month
        elif ref.expiry is not None:
            fields["lastTradeDateOrContractMonth"] = ref.expiry.strftime("%Y%m%d")
        if ref.local_symbol:
            fields["localSymbol"] = ref.local_symbol
        if ref.strike is not None:
            fields["strike"] = float(ref.strike)
        if ref.option_right is not None:
            fields["right"] = ref.option_right.value[0]  # CALL -> "C", PUT -> "P"
        template = Contract(**fields)
        return await self._ib.reqContractDetailsAsync(template)

    async def place_order(
        self,
        native_contract: Any,
        hb_order: HBOrder,
        *,
        options: IbOrderOptions | None = None,
        link_tag: str | None = None,
    ) -> OrderHandle:
        """Submit an order to IB and await the first non-PendingSubmit status update.

        ``link_tag`` (if any) is carried in ``Order.orderRef`` (#250).

        The caller (gateway) is responsible for pre-resolving the contract; this
        method receives the raw ib_async Contract object directly. ``options``
        carries opt-in IB-specific settings (e.g. the Adaptive algo).

        Returns an OrderHandle snapshot reflecting the first meaningful status.
        Raises ConnectionLostError if not connected, ValueError if ``options`` do
        not fit the contract or order type (before any IB call), OrderRejectedError
        if IB rejects the order before statusEvent fires, or asyncio.TimeoutError
        if no status arrives within _first_status_timeout seconds.
        """
        self._require_writable("place_order")
        if not self._error_router.is_connected:
            from market_connector.exchanges.interactive_brokers.exceptions import (  # noqa: PLC0415
                ConnectionLostError,
            )

            raise ConnectionLostError(1100, "transport not connected")

        ib_order = _hb_to_ib_order(hb_order)
        _apply_order_options(ib_order, native_contract, hb_order, options)
        if link_tag is not None:
            ib_order.orderRef = link_tag
        trade = self._submit_leg(native_contract, ib_order)
        return await self._await_leg(trade)

    def _submit_leg(self, native_contract: Any, ib_order: Any) -> Any:
        """Stamp the account, hand *ib_order* to IB and register its initial handle.

        Synchronous on purpose: bracket legs must reach IB back to back, with no await between.
        """
        from market_connector.exchanges.interactive_brokers.order_handle import (  # noqa: PLC0415
            OrderHandle,
        )

        if self.account is not None:
            ib_order.account = self.account
        trade = self._ib.placeOrder(native_contract, ib_order)
        if ib_order.orderRef:
            self._remember(
                self._tagged_orders, str(trade.order.orderId), trade.order, _MAX_TRACKED_PERM_IDS
            )
        self._handle_registry[trade.order.orderId] = OrderHandle.from_trade(
            trade, self._spec.client_id
        )
        return trade

    async def _await_leg(self, trade: Any) -> OrderHandle:
        """Await the first status of a submitted *trade* and record the resulting handle."""
        try:
            new_handle = await self._wait_first_status_update(trade)
        except OrderRejectedError as exc:
            # The router has no trade; attach IB's advanced reject text and the quantity here.
            raise OrderRejectedError(
                exc.error_code,
                exc.message,
                advanced_reject=trade.advancedError or None,
                quantity=str(trade.order.totalQuantity),
            ) from exc
        self._handle_registry[trade.order.orderId] = new_handle
        return new_handle

    def _require_writable(self, op: str) -> None:
        """Raise IbReadOnlyModeError when the session was opened with ``readonly=True``."""
        if self._spec.readonly:
            raise IbReadOnlyModeError(
                f"{op} is not allowed: the transport is connected with "
                "IbConnectionSpec(readonly=True)"
            )

    def _require_connected(self) -> None:
        if not self._error_router.is_connected:
            raise ConnectionLostError(1100, "transport not connected")

    async def place_bracket(
        self,
        native_contract: Any,
        entry: HBOrder,
        take_profit: HBOrder | None,
        stop_loss: HBOrder | None,
        link_tags: Sequence[str] | None = None,
    ) -> IbBracket:
        """Place an entry with attached take-profit and/or stop-loss children as one bracket.

        ``link_tags`` (one per placed leg, entry first) go into ``orderRef`` (#250).

        The entry must be MARKET/LIMIT, the take-profit LIMIT and the stop-loss
        STOP_LOSS/STOP_LOSS_LIMIT; children take the opposite side and the
        entry's amount. At least one child is required (the other may be ``None``).
        All validation runs before any IB call (ValueError). The legs are sent
        back to back with the transmit flag only on the last, so IB activates the
        bracket atomically.

        If any leg fails (rejected, timed out or otherwise), every other placed leg
        not known to be rejected is cancelled. A rejection then raises
        LinkedOrderRejectedError (see ``place_oca``); any other failure re-raises the
        original exception after the rollback. Raises ConnectionLostError if not
        connected.
        """
        from market_connector.exchanges.interactive_brokers.linked_orders import (  # noqa: PLC0415
            IbBracket,
        )

        self._require_writable("place_bracket")
        self._require_connected()
        _validate_bracket(entry, take_profit, stop_loss)
        legs = [o for o in (entry, take_profit, stop_loss) if o is not None]
        ib_orders = [_hb_to_ib_order(o) for o in legs]
        _tag_orders(ib_orders, link_tags)
        parent_id = self._ib.client.getReqId()
        ids = [parent_id, *(self._ib.client.getReqId() for _ in legs[1:])]
        for position, (ib_order, order_id) in enumerate(zip(ib_orders, ids, strict=True)):
            ib_order.orderId = order_id
            ib_order.parentId = 0 if order_id == parent_id else parent_id
            ib_order.transmit = position == len(ib_orders) - 1
        trades = [self._submit_leg(native_contract, o) for o in ib_orders]
        handles = iter(await self._settle_legs(trades))
        return IbBracket(
            parent=next(handles),
            take_profit=None if take_profit is None else next(handles),
            stop_loss=None if stop_loss is None else next(handles),
        )

    async def place_oca(
        self,
        native_contract: Any,
        orders: Sequence[HBOrder],
        oca_type: OcaType = OcaType.CANCEL_WITH_BLOCK,
        link_tags: Sequence[str] | None = None,
    ) -> IbOcaGroup:
        """Place *orders* as one OCA (one-cancels-all) group under a fresh group name.

        ``link_tags`` (one per order, input order) go into ``orderRef`` (#250).

        Needs at least two orders (ValueError before any IB call). Handles come
        back in input order once every member has a first status. If any member
        fails (rejected, timed out or otherwise), every other placed member not known
        to be rejected is cancelled. A rejection raises LinkedOrderRejectedError,
        carrying all handles and any cancel failures; any other failure re-raises the
        original exception after the rollback. Raises ConnectionLostError if not
        connected. Cancelling any one member makes IB cancel the whole group.
        """
        from market_connector.exchanges.interactive_brokers.linked_orders import (  # noqa: PLC0415
            IbOcaGroup,
        )

        self._require_writable("place_oca")
        self._require_connected()
        if len(orders) < 2:
            raise ValueError(f"an OCA group needs at least 2 orders, got {len(orders)}")
        ib_orders = [_hb_to_ib_order(o) for o in orders]
        _tag_orders(ib_orders, link_tags)
        group = f"hb-oca-{uuid.uuid4().hex}"
        for ib_order in ib_orders:
            ib_order.ocaGroup = group
            ib_order.ocaType = int(oca_type)
            ib_order.transmit = True
        trades = [self._submit_leg(native_contract, o) for o in ib_orders]
        handles = await self._settle_legs(trades)
        return IbOcaGroup(group=group, oca_type=oca_type, orders=handles)

    async def _settle_legs(self, trades: list[Any]) -> tuple[OrderHandle, ...]:
        """Await the first status of every leg; roll the group back if any leg fails.

        Rollback rule: only legs known dead (failed with OrderRejectedError) are skipped.
        Every other placed leg, including one that timed out or failed otherwise (it may
        be live at IB), is cancelled; ``cancel_order`` leaves already-terminal trades
        alone. Cancel failures are collected. A rejection raises
        LinkedOrderRejectedError from the original; any other failure (e.g. a status
        timeout) is re-raised unchanged after the rollback.
        """
        results = await asyncio.gather(
            *(self._await_leg(t) for t in trades), return_exceptions=True
        )
        failures = [r for r in results if isinstance(r, BaseException)]
        if not failures:
            return tuple(r for r in results if not isinstance(r, BaseException))
        rejected = next((r for r in failures if isinstance(r, OrderRejectedError)), None)

        handles = tuple(
            self._handle_registry[t.order.orderId] if isinstance(r, BaseException) else r
            for t, r in zip(trades, results, strict=True)
        )
        cancel_errors: dict[int, Exception] = {}
        for handle, result in zip(handles, results, strict=True):
            if isinstance(result, OrderRejectedError):
                continue
            try:
                await self.cancel_order(handle)
            except Exception as exc:  # noqa: BLE001
                if rejected is None:
                    logger.exception("IB rollback cancel of order %s failed", handle.order_id)
                cancel_errors[handle.order_id] = exc
        if rejected is None:
            raise failures[0]
        raise LinkedOrderRejectedError(
            rejected.error_code,
            rejected.message,
            rejected.advanced_reject,
            handles=handles,
            cancel_errors=cancel_errors,
        ) from rejected

    async def what_if(
        self,
        native_contract: Any,
        hb_order: HBOrder,
        *,
        options: IbOrderOptions | None = None,
    ) -> IbWhatIfResult:
        """Ask IB for the margin and commission impact of an order without placing it.

        ``options`` (e.g. the Adaptive algo) are previewed exactly as place_order
        would send them. Nothing is submitted or tracked. Raises IbReadOnlyModeError
        in read-only mode (IB treats whatIf as an order-API request, so a READ_ONLY_API
        Gateway never answers), ConnectionLostError if not connected,
        ValueError/NotImplementedError for orders or ``options``
        that cannot be translated (before any IB call), WhatIfTimeoutError if IB does not
        answer within ``what_if_timeout``; IB errors propagate unchanged.
        """
        self._require_writable("what_if")
        if not self._error_router.is_connected:
            raise ConnectionLostError(1100, "transport not connected")

        from market_connector.exchanges.interactive_brokers.what_if import (  # noqa: PLC0415
            IbWhatIfResult,
        )

        ib_order = _hb_to_ib_order(hb_order)
        _apply_order_options(ib_order, native_contract, hb_order, options)
        if self.account is not None:
            ib_order.account = self.account
        timeout = self._spec.what_if_timeout
        try:
            state = await asyncio.wait_for(
                self._ib.whatIfOrderAsync(native_contract, ib_order), timeout=timeout
            )
        except TimeoutError as exc:
            raise WhatIfTimeoutError(0, f"no what-if answer within {timeout}s") from exc
        err_code = getattr(state, "whatIfErrorCode", 0)
        if err_code:
            raise IbError(int(err_code), str(getattr(state, "whatIfErrorString", "") or ""))
        return IbWhatIfResult.from_order_state(state)

    def _pnl_account(self) -> str:
        """Return the resolved account for a PnL request; guards connection and account."""
        if not self._error_router.is_connected:
            raise ConnectionLostError(1100, "transport not connected")
        if self.account is None:
            raise IbAccountConfigError(
                "no IB account is resolved; set IbConnectionSpec.account_id to request PnL"
            )
        return self.account

    def _acquire_pnl(self, key: tuple[Any, ...]) -> _PnlFeed:
        """Return the live feed for *key* (opening its IB request) with one more user."""
        feed = self._pnl_feeds.get(key)
        if feed is None:
            feed = _PnlFeed(key=key, handler=lambda _pnl: None)
            feed.handler = self._make_pnl_handler(feed)
            event = self._pnl_event(key)
            event += feed.handler
            try:
                self._pnl_request(key)
            except Exception:
                event -= feed.handler
                raise
            self._pnl_feeds[key] = feed
        feed.refs += 1
        return feed

    def _release_pnl(self, feed: _PnlFeed) -> None:
        """Drop one user; the last one unhooks the feed and cancels it at IB."""
        feed.refs -= 1
        if feed.refs <= 0 and self._pnl_feeds.get(feed.key) is feed:
            self._drop_pnl_feed(feed)

    def _drop_pnl_feed(self, feed: _PnlFeed, *, exc: Exception | None = None) -> None:
        """Forget *feed*, detach its handler, fail snapshot waiters with *exc*, cancel at IB."""
        self._pnl_feeds.pop(feed.key, None)
        event = self._pnl_event(feed.key)
        event -= feed.handler
        if exc is not None:
            for fut in feed.waiters:
                if not fut.done():
                    fut.set_exception(exc)
        feed.waiters.clear()
        try:
            self._pnl_cancel(feed.key)
        except Exception as cancel_exc:
            logger.warning("IB cancel of PnL feed %r failed: %s", feed.key, cancel_exc)

    def _pnl_event(self, key: tuple[Any, ...]) -> Any:
        return self._ib.pnlSingleEvent if len(key) == 3 else self._ib.pnlEvent

    def _pnl_request(self, key: tuple[Any, ...]) -> None:
        if len(key) == 3:
            self._ib.reqPnLSingle(*key)
        else:
            self._ib.reqPnL(*key)

    def _pnl_cancel(self, key: tuple[Any, ...]) -> None:
        if len(key) == 3:
            self._ib.cancelPnLSingle(*key)
        else:
            self._ib.cancelPnL(*key)

    def _make_pnl_handler(self, feed: _PnlFeed) -> Callable[[Any], None]:
        """Build the event handler of *feed*: filter by key, convert, store, wake, fan out."""
        from market_connector.exchanges.interactive_brokers.pnl import (  # noqa: PLC0415
            IbPnL,
            IbPositionPnL,
        )

        account = feed.key[0]
        single = len(feed.key) == 3

        def handler(pnl: Any) -> None:
            if pnl.account != account or (single and pnl.conId != feed.key[2]):
                return
            value = IbPositionPnL.from_pnl_single(pnl) if single else IbPnL.from_pnl(pnl)
            feed.latest = value
            for fut in feed.waiters:
                if not fut.done():
                    fut.set_result(value)
            feed.waiters.clear()
            for callback in list(feed.callbacks):
                try:
                    callback(value)
                except Exception:
                    logger.exception("IB PnL callback for %r raised", feed.key)

        return handler

    async def _snapshot_pnl(self, key: tuple[Any, ...]) -> Any:
        """Return the feed's latest value, awaiting the next one if none has arrived yet."""
        feed = self._acquire_pnl(key)
        try:
            if feed.latest is not None:
                return feed.latest
            future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            feed.waiters.append(future)
            try:
                return await self._await_pnl(future)
            finally:
                if future in feed.waiters:
                    feed.waiters.remove(future)
        finally:
            self._release_pnl(feed)

    def _subscribe_pnl_feed(
        self, key: tuple[Any, ...], callback: Callable[[Any], None], channel: str, contract: object
    ) -> SubscriptionHandle:
        feed = self._acquire_pnl(key)
        feed.callbacks.append(callback)

        def cleanup() -> None:
            with contextlib.suppress(ValueError):
                feed.callbacks.remove(callback)
            self._release_pnl(feed)

        return SubscriptionHandle(channel=channel, contract=contract, _cleanup=cleanup)

    async def get_pnl(self) -> IbPnL:
        """Return an account PnL snapshot (reqPnL, first answer, then cancelPnL).

        Raises ConnectionLostError if not connected, IbAccountConfigError if no account
        is resolved, PnlTimeoutError if IB does not answer within ``pnl_timeout``.
        Concurrent calls share one IB subscription; with an active ``subscribe_pnl``
        stream the stream's latest value is returned and nothing is requested or
        cancelled. The first answer may be stale; take a second reading (or stream)
        for a settled daily figure.
        """
        result: IbPnL = await self._snapshot_pnl((self._pnl_account(), ""))
        return result

    async def get_position_pnl(self, con_id: int) -> IbPositionPnL:
        """Return a PnL snapshot for one position (reqPnLSingle, then cancel).

        Same errors and sharing semantics as ``get_pnl``, keyed per ``con_id``.
        """
        result: IbPositionPnL = await self._snapshot_pnl((self._pnl_account(), "", con_id))
        return result

    def subscribe_pnl(self, callback: Callable[[IbPnL], None]) -> SubscriptionHandle:
        """Stream account PnL updates to *callback*; one shared IB request per account.

        Raises ConnectionLostError if not connected, IbAccountConfigError if no account
        is resolved. The stream survives reconnects and is released by ``disconnect()``;
        the IB request is cancelled when the last subscriber (and snapshot) leaves.
        """
        return self._subscribe_pnl_feed((self._pnl_account(), ""), callback, "pnl", None)

    def subscribe_position_pnl(
        self, con_id: int, callback: Callable[[IbPositionPnL], None]
    ) -> SubscriptionHandle:
        """Stream one position's PnL updates to *callback*; shared per ``con_id``.

        Same errors and lifecycle as ``subscribe_pnl``.
        """
        return self._subscribe_pnl_feed(
            (self._pnl_account(), "", con_id), callback, "pnl_single", con_id
        )

    async def _await_pnl(self, future: asyncio.Future[Any]) -> Any:
        timeout = self._spec.pnl_timeout
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            raise PnlTimeoutError(0, f"no PnL answer within {timeout}s") from exc

    async def _wait_first_status_update(self, trade: Any) -> OrderHandle:
        """Await the first meaningful status update for a submitted trade.

        Either statusEvent resolves the future (success path) or the error router
        sets an exception on it (error-before-status race). The try/finally block
        guarantees cleanup of both the statusEvent hook and the pending waiter entry.
        """
        from market_connector.exchanges.interactive_brokers.order_handle import (  # noqa: PLC0415
            OrderHandle,
            is_synthetic_cancel,
            is_unacknowledged,
        )

        fut: asyncio.Future[OrderHandle] = asyncio.get_running_loop().create_future()
        self._error_router._pending_order_waiters[trade.order.orderId] = fut

        def _on_status(*_args: Any) -> None:
            # A synthetic cancel from an informational code is not IB's verdict; keep waiting.
            if is_synthetic_cancel(trade):
                return
            # PendingSubmit/ApiPending are not an acknowledgement; keep waiting.
            if is_unacknowledged(trade):
                return
            try:
                new_handle = OrderHandle.from_trade(trade, self._spec.client_id)
            except ValueError:
                return
            if not fut.done():
                fut.set_result(new_handle)

        trade.statusEvent += _on_status
        try:
            # Missed-ack window (#308): the ack or reject may predate this subscription.
            rejection = self._error_router._unclaimed_order_rejections.pop(
                trade.order.orderId, None
            )
            if rejection is not None:
                fut.set_exception(rejection)
            else:
                _on_status()
            return await asyncio.wait_for(fut, timeout=self._first_status_timeout)
        finally:
            trade.statusEvent -= _on_status
            self._error_router._pending_order_waiters.pop(trade.order.orderId, None)

    async def cancel_order(self, handle: OrderHandle) -> OrderHandle:
        """Cancel an active order and await the first non-PendingCancel status update.

        Idempotent on terminal orders (FILLED, CANCELLED, REJECTED) — returns the
        same handle without calling IB. Active orders call ib.cancelOrder and await
        statusEvent until a non-PendingCancel status is received.

        Args:
            handle: The OrderHandle returned by place_order.

        Returns:
            The updated OrderHandle reflecting the post-cancel status.

        Raises:
            asyncio.TimeoutError: If no decisive status arrives within 10 seconds.
            IbReadOnlyModeError: If the transport is connected with ``readonly=True``.
        """
        self._require_writable("cancel_order")
        from market_connector.exchanges.interactive_brokers.order_handle import (  # noqa: PLC0415
            IBOrderState,
            OrderHandle,
        )

        if not handle.owned:
            raise ValueError(
                f"order {handle.order_id} belongs to client_id {handle.client_id}, not this "
                f"client ({self._spec.client_id}); cannot cancel orders of another API client"
            )

        terminals = {IBOrderState.FILLED, IBOrderState.CANCELLED, IBOrderState.REJECTED}
        if handle.status in terminals:
            return handle

        self._ib.cancelOrder(handle._trade.order)

        fut: asyncio.Future[OrderHandle] = asyncio.get_running_loop().create_future()

        def _on_status(*_args: Any) -> None:
            try:
                new_handle = OrderHandle.from_trade(handle._trade, self._spec.client_id)
            except ValueError:
                return
            # Ignore intermediate PendingCancel — wait for a decisive status.
            if new_handle.raw_status == "PendingCancel":
                return
            if not fut.done():
                fut.set_result(new_handle)

        handle._trade.statusEvent += _on_status
        try:
            new_handle = await asyncio.wait_for(fut, timeout=10.0)
        finally:
            handle._trade.statusEvent -= _on_status

        self._handle_registry[handle._trade.order.orderId] = new_handle
        return new_handle

    def open_orders(self) -> list[OrderHandle]:
        """Return a snapshot of currently-open orders from the ib_async local cache.

        This method is synchronous — ib_async maintains a local in-memory cache of
        active trades; no network round-trip occurs. For each trade returned by
        openTrades(), the handle registry is updated so that callers who hold
        references from place_order() continue to have consistent order_ids.

        Raises ConnectionLostError if the transport is not connected.
        """
        if not self._error_router.is_connected:
            from market_connector.exchanges.interactive_brokers.exceptions import (  # noqa: PLC0415
                ConnectionLostError,
            )

            raise ConnectionLostError(1100, "transport not connected")

        from market_connector.exchanges.interactive_brokers.order_handle import (  # noqa: PLC0415
            OrderHandle,
        )

        trades = self._ib.openTrades()
        result: list[OrderHandle] = []
        for trade in trades:
            order_id = trade.order.orderId
            # Reconstruct to get current status snapshot; registry slot is preserved.
            handle = OrderHandle.from_trade(trade, self._spec.client_id)
            self._handle_registry[order_id] = handle
            result.append(handle)
        return result

    @property
    def client_id(self) -> int:
        """This connection's API client id."""
        return self._spec.client_id

    def open_trades(self) -> list[Any]:
        """Raw ib_async trades from the local ``openTrades()`` cache (all clients).

        Raises ConnectionLostError if the transport is not connected.
        """
        self._require_connected()
        return list(self._ib.openTrades())

    async def completed_trades(self) -> list[Any]:
        """Raw completed trades via ``reqCompletedOrdersAsync(apiOnly=True)``.

        Raises ConnectionLostError if the transport is not connected.
        """
        self._require_connected()
        return list(await self._ib.reqCompletedOrdersAsync(apiOnly=True))

    async def cancel_all(self) -> list[OrderHandle]:
        """Cancel every open order owned by this client, sequentially.

        Orders of other API clients and manual TWS orders are skipped;
        reqGlobalCancel is never used. Every eligible order is attempted.
        Raises ConnectionLostError if the transport is not connected (unwrapped).
        Raises CancelAllError (an ExceptionGroup whose ``cancelled`` lists the
        successful cancels) if any individual cancel fails.
        Raises IbReadOnlyModeError if connected with ``readonly=True``.
        """
        self._require_writable("cancel_all")
        from market_connector.exchanges.interactive_brokers.exceptions import (  # noqa: PLC0415
            CancelAllError,
        )

        targets = [h for h in self.open_orders() if h.owned and not h.manual]
        cancelled: list[OrderHandle] = []
        errors: list[Exception] = []
        failed_ids: list[int] = []
        for handle in targets:
            try:
                cancelled.append(await self.cancel_order(handle))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                failed_ids.append(handle.order_id)
        if errors:
            ids = ", ".join(str(i) for i in failed_ids)
            raise CancelAllError(
                f"cancel_all: {len(errors)} of {len(targets)} cancels failed (order ids: {ids})",
                errors,
                cancelled,
            )
        return cancelled

    def subscribe(
        self,
        channel: str,
        contract: Contract,
        callback: Callable[[Any], None],
        *,
        on_error: Callable[[Exception], None] | None = None,
    ) -> SubscriptionHandle:
        """Register a synchronous callback for IB event-driven market data.

        The callback is registered on a canonical :class:`event_bus.EventBus`
        instance (ADR 0001 Group D, issue #44); ib_async's native
        ``ticker.updateEvent`` remains the upstream trigger (ib_async's own
        API — not reinvented here) and is bridged into publish() calls per
        subscription (one per entry of ``ticker.tickByTicks`` for trades). EventBus.publish
        isolates and logs handler exceptions, replacing the previous
        try/except-around-callback pattern.

        Args:
            channel: "depth" (DOM updates via reqMktDepth) or "trades"
                (tick-by-tick via reqTickByTickData).
            callback: sync Callable[[ticker_or_tick], None]. Never receives an exception.
            on_error: optional keyword-only Callable[[Exception], None]. It is called once
                with the typed error when IB reports 101 (MarketDataLinesExhaustedError) or a
                hard permission code (MarketDataPermissionError) on the stream's reqId; the
                handle is closed and ``handle.error`` set first. Every subscriber sharing the
                contract's stream is failed the same way and the stream's line is released
                and the IB stream cancelled once. An exception raised by it is logged.

        Returns:
            SubscriptionHandle whose .close() unregisters the handler and
            cancels the IB stream.
        """
        if channel not in ("depth", "trades"):
            raise ValueError(f"Unknown subscribe channel {channel!r}; expected 'depth' or 'trades'")

        self._subscribe_seq += 1
        event_key = f"{channel}:{self._subscribe_seq}"
        bus_subscription = self._event_bus.subscribe(event_key, callback)

        def _dispatch_depth(book: DepthBook) -> None:
            self._event_bus.publish(event_key, book)

        def _dispatch_trades(t: Ticker) -> None:
            # ib_async appends each batch to ticker.tickByTicks, then fires updateEvent.
            # A tick with an unset, NaN or None price or size, or a negative size, is skipped,
            # as is ib_async's no-last-trade marker, using the verdict ib_async reached when the
            # tick ARRIVED (recorded by the wrapper hook). Ticks without a recorded verdict fall
            # back to the mirror of wrapper._isNoLastTrade. Zero-size ticks with a real price
            # (e.g. index values) pass.
            ticks = list(t.tickByTicks)
            stream = self._trades_streams.get(active.trades_key)
            wire = stream.wire if stream is not None else None
            verdicts = self._trade_verdicts.verdicts_for(
                wire.req_id if wire is not None else None, t.tickByTicks
            )
            tick_contract = getattr(t, "contract", None) or contract
            close = getattr(t, "close", None)
            for i, tick in enumerate(ticks):
                if type(tick).__name__ in _NON_TRADE_TICK_TYPES:
                    continue  # MidPoint / BidAsk entries are not trades
                verdict = verdicts.get(i)
                if verdict is None:
                    logger.debug("no recorded trade verdict for tick index %d", i)
                    verdict = _is_no_last_trade(tick, tick_contract, close)
                if verdict or _tick_has_unset_number(tick):
                    continue
                self._event_bus.publish(event_key, tick)

        active = _ActiveSubscription(
            event_key=event_key,
            channel=channel,
            contract=contract,
            dispatch=_dispatch_depth if channel == "depth" else _dispatch_trades,
        )
        try:
            # Subscribers share the contract's per-channel stream, which feeds each of them.
            stream = (
                self._acquire_depth(contract)
                if channel == "depth"
                else self._acquire_trades(contract)
            )
        except Exception:
            self._event_bus.unsubscribe(bus_subscription)
            raise
        if channel == "trades":
            active.trades_key = stream.wire.key if stream.wire is not None else None
        else:
            active.trades_key = stream.key  # the stream's stored key, never recomputed
        self._subscriptions[event_key] = active

        def _cleanup() -> None:
            self._subscriptions.pop(event_key, None)
            self._event_bus.unsubscribe(bus_subscription)
            if _fail in stream.subscribers:
                stream.subscribers.remove(_fail)
            if channel == "depth":
                self._release_depth(stream)
            else:
                self._release_trades(stream)

        handle = SubscriptionHandle(channel=channel, contract=contract, _cleanup=_cleanup)

        def _fail(exc: Exception) -> None:
            if handle.closed:
                return
            handle.error = exc
            handle.close()
            if on_error is None:
                return

            def _call_on_error() -> None:
                try:
                    on_error(exc)
                except Exception:
                    logger.exception("on_error callback of %s raised", event_key)
                except asyncio.CancelledError:
                    task = _current_task()
                    if task is not None and task.cancelling() > 0:
                        raise  # the surrounding task really is being cancelled
                    logger.exception("on_error callback of %s raised CancelledError", event_key)

            if self._error_queue is not None:
                self._error_queue.append(_call_on_error)
            else:
                _call_on_error()

        stream.subscribers.append(_fail)
        return handle

    def _acquire_trades(self, contract: Any) -> _Stream:
        """Return the contract's shared trades stream (opening it) with one more user."""
        key = _wire_key(contract)  # ib_async's request identity, not the (shared) conId
        stream = self._trades_streams.get(key)
        if stream is None:

            def hook(ticker: Any, _key: Hashable = key) -> None:
                self._on_trades_update(_key, ticker)

            stream = _Stream(contract=contract, hook=hook, key=key)
            self._attach_trades(stream)
            self._trades_streams[key] = stream
        stream.refs += 1
        return stream

    def _attach_trades(self, stream: _Stream) -> None:
        """Make *stream* a listener of its identity's wire record, opening the request if new.

        The record holds the one market-data line, however many aliases listen on it.
        """
        key = _wire_key(stream.contract)
        wire = self._wires.get(key)
        if wire is None:
            self._require_free_line()
            # Own snapshot: the caller may recycle its contract object after closing.
            wire = _WireRecord(key=key, contract=copy.deepcopy(_native(stream.contract)))
            self._request_wire(wire)
            self._wires[key] = wire
            self._take_line()
        wire.listeners.append(stream)
        stream.wire = wire
        if wire.ticker is not None:
            wire.ticker.updateEvent += stream.hook

    def _release_trades(self, stream: _Stream) -> None:
        """Drop one user; the last one cancels the stream and frees its line."""
        stream.refs -= 1
        if stream.refs <= 0:
            self._drop_trades(stream)

    def _on_trades_update(self, key: Hashable, ticker: Any) -> None:
        """Hand the shared ticker to every trades subscriber of the contract."""
        for sub in list(self._subscriptions.values()):
            if sub.channel == "trades" and sub.trades_key == key:
                sub.dispatch(ticker)

    def _request_wire(self, wire: _WireRecord) -> None:
        """Send the IB tick-by-tick request of a wire record; record its ticker and reqId."""
        ticker, req_id = _issue_request(
            self._ib,
            "tickByTick",
            lambda: self._ib.reqTickByTickData(wire.contract, "AllLast", 0, False),
        )
        wire.ticker = ticker
        wire.req_id = req_id
        if req_id is not None:
            previous = self._trades_by_req_id.get(req_id)
            if previous is not None and previous is not wire:
                self._trade_verdicts.discard(req_id)  # reused reqId: the old record's batch
            self._trades_by_req_id[req_id] = wire

    def _unhook_wire(self, wire: _WireRecord) -> None:
        """Detach every listener's hook and forget the record's reqId route and verdicts.

        The route and verdicts are removed only while they still belong to *wire*: after a
        reconnect another record may already hold a reused reqId.
        """
        if wire.ticker is not None:
            for listener in wire.listeners:
                wire.ticker.updateEvent -= listener.hook
            wire.ticker = None
        req_id, wire.req_id = wire.req_id, None
        if req_id is not None and self._trades_by_req_id.get(req_id) is wire:
            del self._trades_by_req_id[req_id]
            self._trade_verdicts.discard(req_id)

    def _drop_trades(self, stream: _Stream, *, cancel: bool = True) -> None:
        """Forget and unhook a trades *stream*; the last listener closes its wire record.

        A no-op once dropped. The record's line is freed and its request cancelled exactly
        once, when its last listener leaves (unless *cancel* is False: the request is dead).
        """
        key = stream.wire.key if stream.wire is not None else _wire_key(stream.contract)
        if self._trades_streams.get(key) is not stream:
            return
        del self._trades_streams[key]
        wire, stream.wire = stream.wire, None
        if wire is None:
            return
        if wire.ticker is not None:
            wire.ticker.updateEvent -= stream.hook
        wire.listeners = [s for s in wire.listeners if s is not stream]
        if wire.listeners:
            return  # an alias of the same request still listens on it
        self._unhook_wire(wire)
        if self._wires.get(wire.key) is wire:
            del self._wires[wire.key]
            self._release_line()
        if not cancel:
            return
        try:
            self._ib.cancelTickByTickData(wire.contract, "AllLast")
        except Exception as exc:
            logger.warning("IB cancel of trades stream %r failed: %s", stream.contract, exc)

    def _resubscribe_trades(self, wire: _WireRecord, cancel_old: bool) -> None:
        """Move a wire record onto a freshly requested ticker: cancel and reissue it once.

        Every alias listening on it moves together; if the replacement request fails, all of
        them are failed so none stays open on a request that no longer exists.
        """
        if self._wires.get(wire.key) is not wire:
            return  # closed meanwhile (e.g. by a callback of an earlier failure)
        # ib_async keeps the ticker (and its tickByTicks list) while another stream feeds it;
        # the verdicts of ticks already in that list move to the replacement reqId. A foreign
        # list never matches in verdicts_for, so a stale carry-over is harmless.
        owned = wire.req_id is not None and self._trades_by_req_id.get(wire.req_id) is wire
        carried = self._trade_verdicts.entry(wire.req_id) if owned else None
        old_ticker, old_req_id = wire.ticker, wire.req_id
        try:
            self._unhook_wire(wire)
            if cancel_old:
                self._ib.cancelTickByTickData(wire.contract, "AllLast")
            self._request_wire(wire)
            if self._wires.get(wire.key) is not wire:
                # Closed (by a caller thread) while the replacement was being issued.
                self._unhook_wire(wire)
                self._ib.cancelTickByTickData(wire.contract, "AllLast")
                return
            if wire.req_id is None and old_req_id is not None and wire.ticker is old_ticker:
                # ib_async returned the live request unchanged (opened after the new socket's
                # reset): keep its reqId route.
                wire.req_id = old_req_id
                self._trades_by_req_id[old_req_id] = wire
            if wire.ticker is not None:
                for listener in wire.listeners:
                    wire.ticker.updateEvent += listener.hook
                if carried is not None and carried[0] is wire.ticker.tickByTicks:
                    self._trade_verdicts.adopt(wire.req_id, carried)
        except Exception as exc:
            logger.warning("IB resubscribe of trades request %r failed: %s", wire.contract, exc)
            self._fail_streams(list(wire.listeners), exc, cancel=False)

    def resubscribe_all(self, *, cancel_old: bool = True) -> None:
        """Re-issue every open IB request on a fresh ticker.

        Covers shared trades streams, L1 tickers and shared depth streams (idle
        but still open ones included). Bus subscriptions and caller callbacks
        are untouched; only the ticker hooks move, and depth books are cleared.
        Pass ``cancel_old=False`` after a full reconnect, where the old streams
        no longer exist server-side.
        """
        if self._resubscribing:
            # Called from an on_error mid-pass: coalesce into the pending request (OR-ing
            # cancel_old); it runs as a follow-up or a deferred pass once this one ends.
            self._resubscribe_again = cancel_old or bool(self._resubscribe_again)
            return
        self._deferred_left = _DEFERRED_PASSES  # a fresh trigger: new bounded budget
        self._run_resubscribe(cancel_old)

    def _run_resubscribe(self, cancel_old: bool) -> None:
        """One pass, one synchronous follow-up, then at most one deferred pass for the rest."""
        self._resubscribing = True
        try:
            self._resubscribe_pass(cancel_old)
            if self._resubscribe_again is not None:
                cancel_old, self._resubscribe_again = self._resubscribe_again, None
                self._resubscribe_pass(cancel_old)
        except BaseException:
            self._resubscribe_again = None
            raise
        finally:
            self._resubscribing = False
        self._schedule_deferred_pass()

    def _schedule_deferred_pass(self) -> None:
        """Run a request that arrived during the follow-up on a later loop turn (coalesced).

        At most one deferred pass is outstanding; the per-trigger budget bounds the chain so
        subscribers that keep failing and reopening cannot replay forever.
        """
        if self._resubscribe_again is None or self._resubscribe_deferred is not None:
            return
        if self._deferred_left <= 0:
            self._resubscribe_again = None
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._resubscribe_again = None
            return
        self._deferred_left -= 1
        self._resubscribe_deferred = loop.call_soon(self._run_deferred_pass)

    def _run_deferred_pass(self) -> None:
        self._resubscribe_deferred = None
        cancel_old, self._resubscribe_again = self._resubscribe_again, None
        if cancel_old is not None:
            self._run_resubscribe(cancel_old)

    def _resubscribe_pass(self, cancel_old: bool) -> None:
        for wire in list(self._wires.values()):
            self._resubscribe_trades(wire, cancel_old)
        for stream in list(self._l1_streams.values()):
            if self._l1_streams.get(stream.key) is stream:
                self._resubscribe_stream(stream, cancel_old, depth=False)
        for stream in list(self._depth_streams.values()):
            if self._depth_streams.get(stream.key) is stream:
                self._resubscribe_stream(stream, cancel_old, depth=True)
        for feed in list(self._pnl_feeds.values()):
            self._resubscribe_pnl(feed, cancel_old)

    def _resubscribe_pnl(self, feed: _PnlFeed, cancel_old: bool) -> None:
        """Re-issue a PnL request; the handler, callbacks and refs stay in place."""
        feed.latest = None  # pre-drop value is stale; snapshots wait for the fresh one
        try:
            if cancel_old:
                self._pnl_cancel(feed.key)
            self._pnl_request(feed.key)
        except Exception as exc:
            logger.warning("IB resubscribe of PnL feed %r failed: %s", feed.key, exc)

    def _resubscribe_stream(self, stream: _Stream, cancel_old: bool, *, depth: bool) -> None:
        """Move a persistent stream onto a freshly requested ticker."""
        reconnecting = self._supervisor is not None and not self._supervisor.done()
        live = (
            stream.gen == self._gen
            and stream.ticker is not None
            and not self._subscription_ended(stream, depth=depth)
        )
        if reconnecting and not cancel_old and live:
            return  # opened on the new connection during the replay: keep its rows and reqId
        try:
            self._unhook_persistent(stream)
            stream.bids.clear()
            stream.asks.clear()
            if cancel_old:
                self._cancel_persistent(stream, depth=depth)
            self._request_persistent(stream, depth=depth)
        except Exception as exc:
            logger.warning("IB resubscribe of %s stream %r failed: %s", depth, stream.contract, exc)
            self._fail_stream(
                stream,
                depth=depth,
                exc=ConnectionLostError(1100, f"re-subscription failed: {exc}"),
            )
            return
        stream.failure = None
        stream.permission_warning = None
        stream.wake()

    def _request_persistent(self, stream: _Stream, *, depth: bool) -> None:
        """Send the reqMktDepth / reqMktData request and hook its ticker."""
        stream.epoch += 1
        contract = _native(stream.contract)
        if depth:
            ticker, req_id = _issue_request(
                self._ib,
                "mktDepth",
                lambda: self._ib.reqMktDepth(contract, numRows=_DEPTH_ROWS, isSmartDepth=True),
            )
        else:
            ticker, req_id = _issue_request(
                self._ib, "mktData", lambda: self._ib.reqMktData(contract)
            )
        if req_id is None:
            req_id = self._registry_req_id(contract, "mktDepth" if depth else "mktData")
        ticker.updateEvent += stream.hook
        stream.ticker = ticker
        if req_id is not None:
            stream.req_id = req_id
            self._stream_by_req_id.setdefault(req_id, []).append((stream, depth))
        stream.gen = self._gen

    def _subscription_ended(self, stream: _Stream, *, depth: bool) -> bool:
        """True when ib_async's registry no longer holds the stream's subscription (e.g. 316)."""
        subscriptions = getattr(self._ib.wrapper, "subscriptions", None)
        find = getattr(subscriptions, "find_market_data_for_contract", None)
        if find is None:
            return False  # no registry to ask: assume the subscription is alive
        return find(_native(stream.contract), "mktDepth" if depth else "mktData") is None

    def _registry_req_id(self, contract: Any, kind: str) -> int | None:
        """The reqId of an existing ib_async 3 subscription (a re-request draws no new id)."""
        subscriptions = getattr(self._ib.wrapper, "subscriptions", None)
        find = getattr(subscriptions, "find_market_data_for_contract", None)
        sub = find(contract, kind) if find is not None else None
        req_id = getattr(sub, "reqId", None)
        return req_id if isinstance(req_id, int) else None

    def _unhook_persistent(self, stream: _Stream) -> None:
        """Detach the stream's hook and forget its reqId: the current request is going away."""
        if stream.ticker is not None:
            stream.ticker.updateEvent -= stream.hook
            stream.ticker = None
        if stream.req_id is not None:
            entries = [
                e for e in self._stream_by_req_id.get(stream.req_id, []) if e[0] is not stream
            ]
            if entries:
                self._stream_by_req_id[stream.req_id] = entries
            else:
                self._stream_by_req_id.pop(stream.req_id, None)
            stream.req_id = None

    def _cancel_persistent(self, stream: _Stream, *, depth: bool) -> None:
        if depth:
            self._ib.cancelMktDepth(_native(stream.contract), isSmartDepth=True)
        else:
            self._ib.cancelMktData(_native(stream.contract))

    # -- persistent streams -------------------------------------------------

    def _release_all_streams(self) -> None:
        """Cancel every L1, depth and trades stream exactly once and stop idle timers."""
        for streams, depth in ((self._l1_streams, False), (self._depth_streams, True)):
            for stream in list(streams.values()):
                self._drop_stream(streams, stream, depth=depth)
        for trades in list(self._trades_streams.values()):
            self._drop_trades(trades)
        for feed in list(self._pnl_feeds.values()):
            self._drop_pnl_feed(feed, exc=ConnectionLostError(1100, "transport disconnected"))

    def _drop_stream(
        self, streams: dict[Hashable, _Stream], stream: _Stream, *, depth: bool
    ) -> None:
        """Forget *stream*, stop its timer, detach its hook and cancel it at IB."""
        key = stream.key
        if streams.get(key) is stream:
            del streams[key]
            self._release_line()
        if stream.idle is not None:
            stream.idle.cancel()
            stream.idle = None
        self._unhook_persistent(stream)
        stream.wake()
        try:
            self._cancel_persistent(stream, depth=depth)
        except Exception as exc:
            logger.warning("IB cancel of stream %r failed: %s", stream.contract, exc)

    def _fail_stream(
        self,
        stream: _Stream,
        *,
        depth: bool,
        exc: Exception | None = None,
    ) -> None:
        """Release *stream* after a permission or line problem: fail waiters, cancel, forget.

        With *exc*, the depth subscribers sharing the stream are failed after it is dropped,
        so the line is released once and their later close() is a no-op.
        """
        if exc is not None:
            stream.failure = exc
            stream.gen = self._gen  # terminal: waiters raise it now, not after the replay wait
            for fut in stream.waiters:
                if not fut.done():
                    fut.set_result(None)  # woken; _wait_for raises a fresh copy of the failure
        streams = self._depth_streams if depth else self._l1_streams
        if streams.get(stream.key) is stream:
            self._drop_stream(streams, stream, depth=depth)
        if exc is not None:
            subscribers = list(stream.subscribers)
            stream.subscribers.clear()
            self._notify_failures(subscribers, exc)

    def _fail_trades(self, wire: _WireRecord, code: int, msg: str) -> None:
        """Fail every alias listening on a wire record on 101 / a hard permission code.

        The streams are dropped first (line freed, cancelled once), so the subscribers'
        later close() is a no-op. Other codes leave it alone.
        """
        exc: MarketDataPermissionError | MarketDataLinesExhaustedError
        if code in _HARD_PERMISSION_CODES:
            exc = MarketDataPermissionError(code, msg)
        elif code == _MAX_TICKERS_CODE:
            exc = MarketDataLinesExhaustedError(code, msg)
        else:
            return
        self._fail_streams(list(wire.listeners), exc)

    def _fail_streams(self, victims: list[_Stream], exc: Exception, *, cancel: bool = True) -> None:
        """Drop the trades *victims* (the last drop cancels the shared request once), fail them.

        Every handle gets its error and is closed before any user ``on_error`` runs, so a
        callback closing a sibling cannot suppress the sibling's failure.
        """
        for victim in victims:
            self._drop_trades(victim, cancel=cancel)
        notifies = [notify for victim in victims for notify in victim.subscribers]
        for victim in victims:
            victim.subscribers.clear()
        self._notify_failures(notifies, exc)

    def _notify_failures(self, notifies: list[Callable[[Exception], None]], exc: Exception) -> None:
        """Fail every handle first, then run the queued user ``on_error`` callbacks."""
        queued: list[Callable[[], None]] = []
        outer, self._error_queue = self._error_queue, queued
        try:
            for notify in notifies:
                notify(exc)
        finally:
            self._error_queue = outer
        cancelled: asyncio.CancelledError | None = None
        for call in queued:
            try:
                call()
            except asyncio.CancelledError as err:
                cancelled = cancelled or err  # keep draining; re-raised once all have run
        if cancelled is not None:
            raise cancelled

    def _on_stream_error(self, req_id: int, code: int, msg: str) -> None:
        """Route a permission or line-cap code IB reported against a persistent stream's reqId.

        Matches by reqId and code only; unknown reqIds (including -1) and other codes are ignored.
        """
        wire = self._trades_by_req_id.get(req_id)
        if wire is not None:
            self._fail_trades(wire, code, msg)
            return
        for stream, depth in list(self._stream_by_req_id.get(req_id, [])):
            if code in _HARD_PERMISSION_CODES:
                self._fail_stream(stream, depth=depth, exc=MarketDataPermissionError(code, msg))
            elif code == _MAX_TICKERS_CODE:
                self._fail_stream(stream, depth=depth, exc=MarketDataLinesExhaustedError(code, msg))
            elif code in _SOFT_PERMISSION_CODES:
                stream.permission_warning = (code, msg)
            elif code == _DEPTH_HALTED_CODE and depth:
                self._on_depth_halted(stream)

    def _on_depth_halted(self, stream: _Stream) -> None:
        """Error 316: IB ended the depth subscription. Empty the book, re-request when connected.

        During a reconnect the replay path (``_subscription_ended``) re-requests it instead.
        The re-request is deferred one loop turn so ib_async finishes ending the request first.
        """
        # Detach from the halted request: later deltas of the same packet hit the ticker guard.
        self._unhook_persistent(stream)
        stream.bids.clear()
        stream.asks.clear()
        if self._supervisor is not None and not self._supervisor.done():
            return
        epoch = stream.epoch
        try:
            asyncio.get_running_loop().call_soon(self._rerequest_halted, stream, epoch)
        except RuntimeError:
            self._rerequest_halted(stream, epoch)

    def _rerequest_halted(self, stream: _Stream, epoch: int) -> None:
        """Re-issue a halted depth stream on the live connection (line stays held once)."""
        if stream.epoch != epoch:
            return  # a replay already re-requested it: it owns the stream's state
        if self._depth_streams.get(stream.key) is not stream:
            return
        if stream.gen != self._gen or not self._ib.isConnected():
            return
        if self._supervisor is not None and not self._supervisor.done():
            return
        self._resubscribe_stream(stream, cancel_old=False, depth=True)

    def _acquire_depth(self, contract: Any) -> _Stream:
        """Return the contract's shared depth stream (opening it) with one more user."""
        key = _stream_key(contract)
        stream = self._depth_streams.get(key)
        if stream is None:

            def hook(ticker: Any, _key: Hashable = key) -> None:
                self._on_depth_update(self._depth_streams.get(_key), ticker)

            self._require_free_line()
            stream = _Stream(contract=contract, hook=hook, key=key)
            self._request_persistent(stream, depth=True)
            self._depth_streams[key] = stream
            self._take_line()
        if stream.idle is not None:
            stream.idle.cancel()
            stream.idle = None
        stream.refs += 1
        return stream

    def _release_depth(self, stream: _Stream) -> None:
        """Drop one user; the last one arms the idle-release timer."""
        stream.refs -= 1
        if stream.refs > 0 or self._depth_streams.get(stream.key) is not stream:
            return
        if stream.idle is not None:
            stream.idle.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop to run a timer on: nothing can use the stream later, release now.
            self._drop_stream(self._depth_streams, stream, depth=True)
            return
        stream.idle = loop.call_later(self._spec.depth_idle_release, self._idle_expired, stream)

    def _idle_expired(self, stream: _Stream) -> None:
        stream.idle = None
        if stream.refs <= 0 and self._depth_streams.get(stream.key) is stream:
            self._drop_stream(self._depth_streams, stream, depth=True)

    def _on_depth_update(self, stream: _Stream | None, ticker: Any) -> None:
        """Apply the update's raw ``domTicks`` to the own book, then notify."""
        if stream is None or ticker is not stream.ticker or stream.gen != self._gen:
            return  # a late tick from a previous connection's ticker
        for tick in list(getattr(ticker, "domTicks", None) or []):
            self._apply_depth_tick(stream, tick)
        stream.wake()
        bids, asks = _published_levels(stream)
        book = DepthBook(bids=tuple(bids), asks=tuple(asks))
        for sub in list(self._subscriptions.values()):
            if sub.channel == "depth" and sub.trades_key == stream.key:
                sub.dispatch(book)

    @staticmethod
    def _apply_depth_tick(stream: _Stream, tick: Any) -> None:
        """Apply one IB depth row update (insert/update/delete) with IB's shifting rules.

        An update at position == row count appends (as ib_async ``DepthBook.apply``); further
        beyond is dropped. Any insert/update at or past ``_DEPTH_ROWS`` is dropped.
        """
        book = stream.bids if tick.side == 1 else stream.asks
        pos = tick.position
        if tick.operation == 2:
            if 0 <= pos < len(book):
                del book[pos]
            return
        price = decimal_or_none(tick.price)
        size = size_or_none(tick.size)
        # An unset price or size (IB "not provided") is an unknown level: it keeps its row slot as
        # a None placeholder so later positions stay aligned, and is never published.
        level = None if price is None or size is None else (price, size)
        if not 0 <= pos < _DEPTH_ROWS:
            return  # beyond the connector's row cap: dropped
        if tick.operation == 0:
            if pos <= len(book):
                book.insert(pos, level)
                del book[_DEPTH_ROWS:]
        elif tick.operation == 1:
            # Mirrors ib_async DepthBook.apply: an update at the end of the book appends.
            if pos < len(book):
                book[pos] = level
            elif pos == len(book):
                book.append(level)

    def _clear_depth_books(self) -> None:
        """Empty every depth book (IB error 317: depth was reset)."""
        for stream in self._depth_streams.values():
            stream.bids.clear()
            stream.asks.clear()

    def _live_failure(self, stream: _Stream) -> Exception | None:
        """The stream's failure, unless it is a lost-connection one from a closed session.

        A stream from a previous connection generation is waiting for its replay: once the
        socket is open again its recorded failure is not raised, requests wait for fresh data.
        """
        if stream.gen != self._gen and self._ib.isConnected():
            return None
        return stream.failure

    async def _wait_for(
        self,
        stream: _Stream,
        ready: Callable[[], Any],
        what: str,
        *,
        depth: bool,
        partial: Callable[[], Any] | None = None,
    ) -> Any:
        """Return ``ready()`` once it is not None, waking on *stream* updates.

        Raises the stream's recorded terminal failure, MarketDataTimeoutError after
        ``market_data_timeout`` seconds, or MarketDataPermissionError (releasing the
        stream) if IB flagged a SOFT permission problem on it and no data arrived.
        At the deadline a non-None ``partial()`` is returned before either is raised.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._spec.market_data_timeout
        while True:
            failure = self._live_failure(stream)
            if failure is not None:
                raise _fresh_copy(failure)
            # Waiting for the replay, or detached after 316 and awaiting its re-request.
            stale = stream.gen != self._gen or stream.ticker is None
            result = None if stale else ready()
            if result is not None:
                return result
            remaining = deadline - loop.time()
            if remaining <= 0:
                if stale and stream.failure is not None:
                    raise _fresh_copy(stream.failure)
                if not stale and partial is not None and (result := partial()) is not None:
                    return result
                if not stale and stream.permission_warning is not None:
                    code, msg = stream.permission_warning
                    # Shared depth streams may feed other holders: release only if sole holder.
                    if stream.refs <= 1:
                        # Record the terminal failure first so concurrent waiters raise it too.
                        stream.failure = MarketDataPermissionError(code, msg)
                        stream.gen = self._gen
                        self._fail_stream(stream, depth=depth)
                    raise MarketDataPermissionError(code, msg)
                raise MarketDataTimeoutError(
                    0, f"no {what} for {stream.contract!r} within {self._spec.market_data_timeout}s"
                )
            fut: asyncio.Future[None] = loop.create_future()
            stream.waiters.append(fut)
            try:
                await asyncio.wait_for(fut, remaining)
            except TimeoutError:
                continue  # one last ready() check, then the deadline branch raises
            finally:
                if fut in stream.waiters:
                    stream.waiters.remove(fut)

    async def top_of_book(self, contract: Any) -> tuple[Decimal, Decimal]:
        """Return (bid, ask) from the persistent L1 ticker for *contract*.

        Raises MarketDataTimeoutError when both sides are not valid within
        ``IbConnectionSpec.market_data_timeout``.
        """
        key = _stream_key(contract)
        stream = self._l1_streams.get(key)
        if stream is None:
            self._require_free_line()
            stream = _Stream(contract=contract, hook=lambda _ticker: self._wake_l1(key), key=key)
            self._request_persistent(stream, depth=False)
            self._l1_streams[key] = stream
            self._take_line()

        def ready() -> tuple[Decimal, Decimal] | None:
            ticker = stream.ticker
            if ticker is None:
                return None
            bid, ask = decimal_or_none(ticker.bid), decimal_or_none(ticker.ask)
            # Unset values are None: NaN/UNSET_DOUBLE on 2.x, None on ib_async 3.0.
            # IB also uses -1 for "no value", which the > 0 check rejects.
            if bid is not None and ask is not None and bid > 0 and ask > 0:
                return bid, ask
            return None

        result: tuple[Decimal, Decimal] = await self._wait_for(
            stream, ready, "top of book", depth=False
        )
        return result

    def _wake_l1(self, key: Hashable) -> None:
        stream = self._l1_streams.get(key)
        if stream is not None:
            stream.wake()

    async def depth_snapshot(
        self, contract: Any
    ) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
        """Return (bids, asks) as (price, size) levels from the shared depth stream.

        Raises MarketDataTimeoutError when no depth arrives within
        ``IbConnectionSpec.market_data_timeout`` on either side. A book that is
        still one-sided at the timeout is returned as-is.
        """
        stream = self._acquire_depth(contract)

        # #450: wait for BOTH sides; IB delivers bid and ask rows separately, so
        # returning on the first side yields a one-sided snapshot.
        def ready() -> tuple[list, list] | None:
            bids, asks = _published_levels(stream)
            if bids and asks:
                return bids, asks
            return None

        # A stream failure or disconnect raises (never a stale partial book); at the
        # deadline a one-sided book is returned, even past a soft permission warning.
        def partial() -> tuple[list, list] | None:
            bids, asks = _published_levels(stream)
            return (bids, asks) if bids or asks else None

        try:
            result: tuple[
                list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]
            ] = await self._wait_for(stream, ready, "depth", depth=True, partial=partial)
            return result
        finally:
            self._release_depth(stream)

    def subscribe_connection_state(
        self, callback: Callable[[ConnectionStateEvent], None]
    ) -> SubscriptionHandle:
        """Observe connection state changes; the handle's close() unsubscribes."""
        bus_subscription = self._event_bus.subscribe(CONNECTION_TOPIC, callback)
        return SubscriptionHandle(
            channel=CONNECTION_TOPIC,
            contract=None,
            _cleanup=lambda: self._event_bus.unsubscribe(bus_subscription),
        )

    @property
    def stale_farms(self) -> frozenset[str]:
        """Names of data farms currently reported broken ("market", "hmds", "secdef")."""
        return frozenset(self._error_router._stale_farms)

    def subscribe_farm_status(
        self, callback: Callable[[FarmStatusEvent], None]
    ) -> SubscriptionHandle:
        """Observe data-farm status changes; the handle's close() unsubscribes."""
        bus_subscription = self._event_bus.subscribe(FARM_TOPIC, callback)
        return SubscriptionHandle(
            channel=FARM_TOPIC,
            contract=None,
            _cleanup=lambda: self._event_bus.unsubscribe(bus_subscription),
        )

    def _on_farm_status(self, farm: str, ok: bool, code: int, msg: str) -> None:
        """Mirror IB-originated farm status codes (2103..2158) onto the bus."""
        self._event_bus.publish(FARM_TOPIC, FarmStatusEvent(farm, ok, code, msg))

    def cancel_reason(self, order_id: int) -> str | None:
        """Return IB's code-202 cancellation text for *order_id*, or None if unknown."""
        return self._error_router._cancel_reasons.get(order_id)

    def subscribe_fills(self, callback: Callable[[FillEvent], None]) -> SubscriptionHandle:
        """Observe executions (live and reconciled); the handle's close() unsubscribes."""
        bus_subscription = self._event_bus.subscribe(FILL_TOPIC, callback)
        return SubscriptionHandle(
            channel=FILL_TOPIC,
            contract=None,
            _cleanup=lambda: self._event_bus.unsubscribe(bus_subscription),
        )

    def subscribe_fees(self, callback: Callable[[FeeEvent], None]) -> SubscriptionHandle:
        """Observe execution fees (live and reconciled); the handle's close() unsubscribes."""
        bus_subscription = self._event_bus.subscribe(FEE_TOPIC, callback)
        return SubscriptionHandle(
            channel=FEE_TOPIC,
            contract=None,
            _cleanup=lambda: self._event_bus.unsubscribe(bus_subscription),
        )
