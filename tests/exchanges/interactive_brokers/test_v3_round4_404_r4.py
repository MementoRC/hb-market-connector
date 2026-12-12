"""Red tests, round 4: ib_async 3 review findings J1, J3, J4 (#157, PR #404).

* J1: an unset-sentinel execution quantity (IB UNSET_DECIMAL) is never published as a fill size.
* J3: an unset ``totalQuantity`` on an order reads as unknown (None), not as an exception.
* J4: a fill whose broker execution time is the epoch default is ordered by its receipt time.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest

from market_connector.exchanges.interactive_brokers.order_handle import OrderHandle
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from ._doubles import MockIb, make_fill

pytest.importorskip("ib_async")

_IB_PATH = "market_connector.exchanges.interactive_brokers.transport.IB"
ACCT = "DU1111111"
LIVE_ID = "0001f4e8.6700a1b2.01.01"
HIST_ID = "0001f4e8.6700a1b3.01.01"
# ib_async 3 util.py: UNSET_DECIMAL = Decimal(2**127 - 1), IB's "not provided" for decimal fields.
UNSET_DECIMAL = Decimal(2**127 - 1)
# ib_async 3 util.py: EPOCH, the default Execution.time when the broker supplies no time.
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _make() -> tuple[IbGatewayTransport, MockIb]:
    ib = MockIb()
    ib.managed_accounts = [ACCT]
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))

    async def fake_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    transport._sleep = fake_sleep
    return transport, ib


def _order_trade(total_quantity: Any) -> Any:
    """Real ib_async Trade whose order carries *total_quantity* as given."""
    from ib_async import Contract, Order, OrderStatus, Trade  # noqa: PLC0415

    return Trade(
        contract=Contract(symbol="AAPL"),
        order=Order(orderId=7, clientId=5, action="BUY", totalQuantity=total_quantity),
        orderStatus=OrderStatus(orderId=7, status="Submitted"),
    )


# --------------------------------------------------------------------------- J1


async def test_unset_sentinel_fill_quantity_is_never_published_as_a_size() -> None:
    transport, ib = _make()
    await transport.connect()
    unset = make_fill(LIVE_ID, shares=UNSET_DECIMAL)
    valid = make_fill(HIST_ID)
    ib.executions_result = [unset, valid]

    result = await transport.get_fills(dt.datetime(2026, 1, 1, tzinfo=dt.UTC))

    assert UNSET_DECIMAL not in [event.size for event, _fee in result]
    assert HIST_ID in [event.exec_id for event, _fee in result]


# --------------------------------------------------------------------------- J3


def test_total_quantity_is_none_when_ib_leaves_it_unset() -> None:
    handle = OrderHandle.from_trade(_order_trade(None))

    assert handle.total_quantity is None


# --------------------------------------------------------------------------- J4


async def test_fill_without_broker_time_is_ordered_by_receipt_time() -> None:
    transport, ib = _make()
    await transport.connect()
    # Broker time absent (epoch default), receipt at 12:00: it is later than the 11:00 fill.
    no_time = make_fill(LIVE_ID)
    no_time.time = dt.datetime(2026, 1, 2, 12, 0, tzinfo=dt.UTC)
    no_time.execution.time = EPOCH
    # History row: receipt time and broker execution time are both 11:00.
    timed = make_fill(HIST_ID)
    timed.time = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.UTC)
    timed.execution.time = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.UTC)
    ib.executions_result = [no_time, timed]

    result = await transport.get_fills(dt.datetime(2026, 1, 1, tzinfo=dt.UTC))

    assert [fill.exec_id for fill, _fee in result] == [HIST_ID, LIVE_ID]
