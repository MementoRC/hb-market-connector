"""RED acceptance tests for #335 (Interactive Brokers): snapshot cid == link tag, tag -> handle.

Contract pinned here (none of it exists yet):

* Whenever a link tag exists (``orderRef`` decodes), ``get_leg(...).client_order_id`` is the tag,
  for open orders and on the completed-order path. ``str(orderId)`` stays in no LegSnapshot field
  (``venue_order_id`` is the permId); with no tag (empty or foreign ``orderRef``) the snapshot keeps
  ``client_order_id == str(orderId)``.
* ``get_leg(...).client_order_id == LegFill.client_order_id == tag`` for the same order.
* ``IbGatewayGateway.order_handle_for_tag(tag) -> OrderHandle | None`` (async, leg-lookup mixin):
  resolves via the open trades + ``orderRef``; the handle is accepted by ``cancel_order``. Returns
  ``None`` for unknown tags, foreign/non-mcl ``orderRef`` values, and orders that are not open
  (completed, or a terminal status still lingering in the open-trade cache).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from market_connector.exchanges.interactive_brokers.ib_gateway import IbGatewayGateway
from market_connector.exchanges.interactive_brokers.order_handle import OrderHandle
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport
from market_connector.orders import HBOrder, OrderType, TradeType

from ._doubles import MockIb, make_fill

if TYPE_CHECKING:
    from market_connector.protocols import LegFill

pytest.importorskip("ib_async")

OWN = 5
SYMBOL = "AAPL"
TAG = "mcl-5-1"
OTHER_TAG = "mcl-5-2"
_IB_PATH = "market_connector.exchanges.interactive_brokers.transport.IB"
ACCT = "DU1111111"


def _trade(
    order_id: int,
    *,
    ref: str | None,
    status: str = "Submitted",
    perm_id: int = 0,
    client_id: int = OWN,
) -> SimpleNamespace:
    return SimpleNamespace(
        contract=SimpleNamespace(symbol=SYMBOL, conId=1),
        order=SimpleNamespace(
            orderId=order_id,
            clientId=client_id,
            permId=perm_id,
            orderRef=ref,
            account="DU1",
            action="BUY",
            totalQuantity=10,
        ),
        orderStatus=SimpleNamespace(status=status, filled=0.0, avgFillPrice=0.0),
        log=[],
        statusEvent=MagicMock(),
    )


def _build(
    open_trades: list[Any], completed: list[Any] | None = None
) -> tuple[IbGatewayGateway, MagicMock]:
    ib = MagicMock()
    ib.isConnected = MagicMock(return_value=True)
    ib.openTrades = MagicMock(return_value=list(open_trades))
    ib.reqCompletedOrdersAsync = AsyncMock(return_value=list(completed or []))
    ib.errorEvent = MagicMock()
    ib.errorEvent.__iadd__ = MagicMock()
    ib.errorEvent.__isub__ = MagicMock()
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(client_id=OWN))
    transport._error_router._is_connected = True
    resolver = MagicMock()
    native = SimpleNamespace(symbol=SYMBOL, conId=1)
    resolver.resolve_from_pair = AsyncMock(return_value=SimpleNamespace(native=native))
    resolver.resolve = AsyncMock(return_value=SimpleNamespace(native=native))
    gateway = IbGatewayGateway(transport=transport, signer=MagicMock(), contract_resolver=resolver)
    return gateway, ib


class TestSnapshotClientOrderIdIsTag:
    async def test_open_order_cid_is_tag_by_link_tag(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, perm_id=987)])

        snap = await gateway.get_leg(SYMBOL, link_tag=TAG)

        assert snap is not None
        assert snap.client_order_id == TAG
        assert snap.link_tag == TAG
        assert snap.venue_order_id == "987"

    async def test_open_order_cid_is_tag_by_order_id_lookup(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, perm_id=987)])

        snap = await gateway.get_leg(SYMBOL, client_order_id="11")

        assert snap is not None
        assert snap.client_order_id == TAG
        assert snap.link_tag == TAG

    async def test_list_open_legs_cid_is_tag(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, perm_id=987)])

        (snap,) = await gateway.list_open_legs(SYMBOL)

        assert snap.client_order_id == TAG

    async def test_completed_order_cid_is_tag_by_link_tag(self) -> None:
        gateway, _ = _build([], [_trade(0, ref=TAG, status="Filled", perm_id=987, client_id=0)])

        snap = await gateway.get_leg(SYMBOL, link_tag=TAG)

        assert snap is not None
        assert snap.client_order_id == TAG
        assert snap.venue_order_id == "987"

    async def test_completed_order_by_order_id_restamps_tag_not_supplied_id(self) -> None:
        gateway, _ = _build([], [_trade(0, ref=TAG, status="Filled", perm_id=987, client_id=0)])
        with patch.object(gateway._transport, "perm_id_for", return_value=987):
            snap = await gateway.get_leg(SYMBOL, client_order_id="11")

        assert snap is not None
        assert snap.client_order_id == TAG

    @pytest.mark.parametrize("ref", ["", None, "coinbase-1", "mcl-05-1"])
    async def test_without_tag_cid_stays_order_id_open(self, ref: str | None) -> None:
        gateway, _ = _build([_trade(11, ref=ref)])

        snap = await gateway.get_leg(SYMBOL, client_order_id="11")

        assert snap is not None
        assert snap.client_order_id == "11"
        assert snap.link_tag is None

    async def test_without_tag_cid_stays_supplied_id_on_completed_path(self) -> None:
        gateway, _ = _build([], [_trade(0, ref="", status="Filled", perm_id=987, client_id=0)])
        with patch.object(gateway._transport, "perm_id_for", return_value=987):
            snap = await gateway.get_leg(SYMBOL, client_order_id="11")

        assert snap is not None
        assert snap.client_order_id == "11"
        assert snap.link_tag is None


class FillIb(MockIb):
    """MockIb that acknowledges placed orders and exposes them via ``openTrades``."""

    def placeOrder(self, contract: Any, order: Any) -> Any:  # noqa: N802
        trade = super().placeOrder(contract, order)
        asyncio.get_running_loop().call_later(
            0.02, self.emit_status, trade.order.orderId, "Submitted"
        )
        return trade

    def openTrades(self) -> list:  # noqa: N802
        return list(self.trades_by_order_id.values())


async def _fill_gateway() -> tuple[IbGatewayGateway, FillIb]:
    ib = FillIb()
    ib.managed_accounts = [ACCT]
    ib.client.next_req_id = 500
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))
    await transport.connect()
    transport._first_status_timeout = 0.5
    native = SimpleNamespace(symbol=SYMBOL, secType="STK", conId=1)
    resolver = MagicMock()
    resolver.resolve = AsyncMock(return_value=SimpleNamespace(native=native))
    resolver.resolve_from_pair = AsyncMock(return_value=SimpleNamespace(native=native))
    gateway = IbGatewayGateway(transport=transport, signer=MagicMock(), contract_resolver=resolver)
    return gateway, ib


class TestLookupAgreesWithFill:
    async def test_get_leg_cid_equals_leg_fill_cid_equals_tag(self) -> None:
        gateway, ib = await _fill_gateway()
        order = HBOrder(
            order_type=OrderType.LIMIT, side=TradeType.BUY, amount=Decimal(10), price=Decimal(100)
        )
        await gateway.place_order(MagicMock(), order, link_tag=TAG)  # type: ignore[call-arg]
        oid = int(ib.placed_orders[-1].orderId)
        fills: list[LegFill] = []
        gateway.subscribe_leg_fills(fills.append)

        ib.execDetailsEvent(
            None,
            make_fill("e1.01", order_id=oid, cum_qty=4, price=101.25, shares=4, order_ref=TAG),
        )
        snap = await gateway.get_leg(SYMBOL, link_tag=TAG)

        (fill,) = fills
        assert snap is not None
        assert fill.client_order_id == TAG
        assert snap.client_order_id == fill.client_order_id
        assert snap.client_order_id != str(oid)


class TestOrderHandleForTag:
    async def test_known_open_tag_returns_handle_cancel_order_accepts(self) -> None:
        trade = _trade(11, ref=TAG, perm_id=987)
        gateway, _ = _build([_trade(12, ref=OTHER_TAG), trade])

        handle = await gateway.order_handle_for_tag(TAG)

        assert isinstance(handle, OrderHandle)
        assert handle._trade is trade
        with patch.object(
            gateway._transport, "cancel_order", AsyncMock(return_value=handle)
        ) as cancel:
            assert await gateway.cancel_order(handle) is handle
        cancel.assert_awaited_once_with(handle)

    async def test_unknown_tag_returns_none(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG)])

        assert await gateway.order_handle_for_tag("mcl-9-9") is None

    @pytest.mark.parametrize("ref", ["", None, "manual-TWS-order", "coinbase-1", "mcl-05-1"])
    async def test_foreign_order_ref_is_never_matched(self, ref: str | None) -> None:
        gateway, _ = _build([_trade(11, ref=ref)])

        assert await gateway.order_handle_for_tag(ref or "") is None
        assert await gateway.order_handle_for_tag(TAG) is None

    async def test_completed_order_is_not_returned(self) -> None:
        gateway, _ = _build([], [_trade(0, ref=TAG, status="Filled", perm_id=987, client_id=0)])

        assert await gateway.order_handle_for_tag(TAG) is None

    @pytest.mark.parametrize("status", ["Cancelled", "Filled", "Inactive"])
    async def test_terminal_trade_still_in_open_cache_is_not_returned(self, status: str) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, status=status, perm_id=987)])

        assert await gateway.order_handle_for_tag(TAG) is None
