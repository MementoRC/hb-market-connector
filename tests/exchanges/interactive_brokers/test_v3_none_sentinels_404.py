"""Red tests for ib_async 3 None-sentinel handling in the IB transport (#157, PR #404 review).

ib_async 3 reports unset numerics as None and numbers as Decimal. These pin:

* F1: an execution with an unset price/shares/cumQty neither raises out of the handler nor
  poisons the seen-set, so a later complete copy of the same execId is still emitted.
* F2: one position with avgCost=None does not abort the position lookup; its ``avg_cost`` is
  None (unknown, never 0, as ``IbAccountSummary`` already does) and the others are returned.
* F3: a refused what-if (``OrderState.whatIfErrorCode != 0``) surfaces as an ``IbError`` with the
  broker code and reason, as a 2.x refusal does, not as an empty preview.
* F4: fees are read from ``commissionAndFees`` (no deprecated ``commission``) and kept exact.
"""

from __future__ import annotations

import asyncio
import warnings
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import IbError
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import (
    FeeEvent,
    FillEvent,
    IbGatewayTransport,
)
from market_connector.orders import HBOrder, OrderType, TradeType

from ._doubles import MockIb, make_fill, make_order_state

pytest.importorskip("ib_async")

_IB_PATH = "market_connector.exchanges.interactive_brokers.transport.IB"
ACCT = "DU1111111"
EXEC_ID = "0001f4e8.6700a1b2.01.01"


def _make() -> tuple[IbGatewayTransport, MockIb]:
    ib = MockIb()
    ib.managed_accounts = [ACCT]
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))

    async def fake_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    transport._sleep = fake_sleep
    return transport, ib


# --------------------------------------------------------------------------- F1


@pytest.mark.parametrize("unset_field", ["price", "shares", "cumQty"])
async def test_incomplete_execution_does_not_poison_seen_set(unset_field: str) -> None:
    transport, ib = _make()
    fills: list[FillEvent] = []
    transport.subscribe_fills(fills.append)
    await transport.connect()

    incomplete = make_fill(EXEC_ID)
    setattr(incomplete.execution, unset_field, None)
    ib.execDetailsEvent(None, incomplete)  # must not raise out of the handler
    assert fills == []

    ib.execDetailsEvent(None, make_fill(EXEC_ID))
    assert [f.exec_id for f in fills] == [EXEC_ID]
    assert fills[0].price == Decimal("101.25")
    assert fills[0].size == Decimal(10)
    assert fills[0].cum_qty == Decimal(10)


# --------------------------------------------------------------------------- F2


def _position(symbol: str, con_id: int, avg_cost: Decimal | None) -> SimpleNamespace:
    return SimpleNamespace(
        account=ACCT,
        contract=SimpleNamespace(
            symbol=symbol,
            secType="STK",
            conId=con_id,
            exchange="SMART",
            primaryExchange="NASDAQ",
            currency="USD",
        ),
        position=Decimal(10),
        avgCost=avg_cost,
    )


async def test_position_with_unset_avg_cost_does_not_abort_lookup() -> None:
    transport, ib = _make()
    ib.position_rows = [
        _position("AAPL", 1, Decimal("150.25")),
        _position("MSFT", 2, None),
        _position("IBM", 3, Decimal("99.5")),
    ]
    await transport.connect()

    positions = await transport.get_positions()

    assert [p.symbol for p in positions] == ["AAPL", "MSFT", "IBM"]
    assert positions[0].avg_cost == Decimal("150.25")
    assert positions[1].avg_cost is None
    assert positions[2].avg_cost == Decimal("99.5")


# --------------------------------------------------------------------------- F3


async def test_refused_what_if_surfaces_code_and_reason() -> None:
    transport, ib = _make()
    await transport.connect()
    ib.what_if_result = make_order_state(
        whatIfErrorCode=201, whatIfErrorString="Order rejected - reason: insufficient margin"
    )
    order = HBOrder(
        order_type=OrderType.LIMIT,
        side=TradeType.BUY,
        amount=Decimal(10),
        price=Decimal("150.25"),
    )

    with pytest.raises(IbError) as excinfo:
        await transport.what_if(MagicMock(), order)

    assert excinfo.value.error_code == 201
    assert "insufficient margin" in excinfo.value.message


# --------------------------------------------------------------------------- F4


async def _fee_for(report: Any) -> list[FeeEvent]:
    transport, ib = _make()
    fees: list[FeeEvent] = []
    transport.subscribe_fees(fees.append)
    await transport.connect()
    ib.commissionReportEvent(None, make_fill(EXEC_ID, report=report), report)
    return fees


async def test_fee_read_from_commission_and_fees_not_deprecated_alias() -> None:
    # A 3.x report: commissionAndFees only. Reading ``commission`` would raise.
    report = SimpleNamespace(
        execId=EXEC_ID, commissionAndFees=Decimal("1.05"), currency="USD", realizedPNL=None
    )
    fees = await _fee_for(report)
    assert [f.fee for f in fees] == [Decimal("1.05")]


async def test_fee_decimal_kept_exact_without_deprecation_warning() -> None:
    from ib_async import CommissionReport  # noqa: PLC0415

    exact = Decimal("1.0500000000000000001")  # not representable as a float
    report = CommissionReport(execId=EXEC_ID, commissionAndFees=exact, currency="USD")
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        fees = await _fee_for(report)
    assert [f.fee for f in fees] == [exact]
