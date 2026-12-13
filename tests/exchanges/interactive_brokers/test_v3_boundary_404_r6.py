"""Red tests, round 6: ib_async 3 numeric, execId and time boundary (#157, PR #404).

* A: boundary contract for ``_ib_numbers`` (is_unset, size_or_none) and ``_exec_ids``
  (parse_exec_id). Section A may fail with ImportError/AttributeError until those names exist.
* B1-B15: observable surfaces that must treat IB "not provided" values (UNSET_DOUBLE,
  UNSET_DECIMAL, the ~1.7e38 finite size, NaN) as unknown, and order fills by a real time.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import sys
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from market_connector.exchanges.interactive_brokers import _ib_numbers
from market_connector.exchanges.interactive_brokers.order_handle import IBOrderState, OrderHandle
from market_connector.exchanges.interactive_brokers.pnl import IbPositionPnL
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.trading_rules import IbTradingRules
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from ._doubles import MockIb, make_fill
from .test_leg_filled_fallback_326 import ORDER_ID, SYMBOL, _build, _open
from .test_market_data_mixin import ConcreteMarketDataHost, FakeResolver, FakeTransport
from .test_subscriptions_mixin import ConcreteSubscriptionsHost

pytest.importorskip("ib_async")

_IB_PATH = "market_connector.exchanges.interactive_brokers.transport.IB"
ACCT = "DU1111111"
LIVE_ID = "0001f4e8.6700a1b2.01.01"
HIST_ID = "0001f4e8.6700a1b3.01.01"
PERM_ID = 987654  # make_execution default permId
UNSET_DOUBLE = sys.float_info.max
UNSET_DECIMAL = Decimal(2**127 - 1)
FINITE_UNSET_SIZE = 1.7e38  # finite float ib_async produces for unset depth/trade sizes
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
FILL_DAY = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


def _make() -> tuple[IbGatewayTransport, MockIb]:
    ib = MockIb()
    ib.managed_accounts = [ACCT]
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))

    async def fake_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    transport._sleep = fake_sleep
    return transport, ib


def _trade(
    *, status: str = "Submitted", filled: Any = None, avg_px: Any = 0.0, total: Any = 10
) -> Any:
    """Real ib_async Trade carrying the given orderStatus and totalQuantity."""
    from ib_async import Contract, Order, OrderStatus, Trade  # noqa: PLC0415

    return Trade(
        contract=Contract(symbol="AAPL"),
        order=Order(orderId=7, clientId=5, action="BUY", totalQuantity=total),
        orderStatus=OrderStatus(orderId=7, status=status, filled=filled, avgFillPrice=avg_px),
    )


# --------------------------------------------------------------------------- A


@pytest.mark.parametrize(
    "value",
    [
        None,
        float("nan"),
        float("inf"),
        float("-inf"),
        UNSET_DOUBLE,
        UNSET_DECIMAL,
        FINITE_UNSET_SIZE,
        Decimal("1e38"),
    ],
)
def test_is_unset_is_true_for_every_not_provided_value(value: Any) -> None:
    assert _ib_numbers.is_unset(value)


@pytest.mark.parametrize(
    "value", [0, 0.0, -1, -5, 1.5, Decimal("0"), Decimal("-5"), Decimal("0.5"), Decimal("9.9e37")]
)
def test_is_unset_is_false_for_real_values_including_zero(value: Any) -> None:
    assert not _ib_numbers.is_unset(value)


def test_decimal_or_none_rejects_finite_unset_size() -> None:
    assert _ib_numbers.decimal_or_none(FINITE_UNSET_SIZE) is None


def test_size_or_none_drops_negatives_and_keeps_exact_values() -> None:
    assert _ib_numbers.size_or_none(-1) is None
    assert _ib_numbers.size_or_none(Decimal("-5")) is None
    assert _ib_numbers.size_or_none(Decimal("0.5")) == Decimal("0.5")


@pytest.mark.parametrize(
    ("exec_id", "expected"),
    [
        ("e1.01", ("e1", 1)),
        ("e1.02", ("e1", 2)),
        ("0000e1a7.65b4d0c1.01.01", ("0000e1a7.65b4d0c1.01", 1)),
        ("a.b.c.A", ("a.b.c.A", -1)),
        ("a.b.c.B", ("a.b.c.B", -1)),
        ("x", ("x", -1)),
    ],
)
def test_parse_exec_id_groups_only_numeric_revisions(exec_id: str, expected: tuple) -> None:
    from market_connector.exchanges.interactive_brokers._exec_ids import (  # noqa: PLC0415
        parse_exec_id,
    )

    assert parse_exec_id(exec_id) == expected


# --------------------------------------------------------------------------- B1


async def test_unset_cum_qty_is_not_recorded_as_observed_fill_total() -> None:
    transport, ib = _make()
    await transport.connect()

    ib.execDetailsEvent(None, make_fill(LIVE_ID, cum_qty=UNSET_DECIMAL))
    assert transport.observed_cum_qty(PERM_ID, None) is None

    ib.execDetailsEvent(None, make_fill(HIST_ID, cum_qty=10))
    assert transport.observed_cum_qty(PERM_ID, None) == Decimal(10)


# --------------------------------------------------------------------------- B2


def test_unset_order_status_filled_does_not_promote_to_partially_filled() -> None:
    handle = OrderHandle.from_trade(_trade(status="Submitted", filled=UNSET_DECIMAL))

    assert handle.status is IBOrderState.SUBMITTED
    assert handle.filled_qty == 0


# --------------------------------------------------------------------------- B3


@pytest.mark.parametrize("avg_px", [UNSET_DOUBLE, float("nan")])
def test_unset_or_nan_avg_fill_price_reads_as_none(avg_px: float) -> None:
    handle = OrderHandle.from_trade(_trade(status="Submitted", filled=0, avg_px=avg_px))

    assert handle.avg_fill_price is None


# --------------------------------------------------------------------------- B4


@pytest.mark.parametrize(
    ("filled", "total"),
    [(UNSET_DECIMAL, 10.0), (UNSET_DECIMAL, UNSET_DECIMAL)],
)
async def test_leg_with_unset_filled_or_total_is_never_reported_filled(
    filled: Any, total: Any
) -> None:
    # (filled 10, total unset) already keeps the leg open; only the unset-filled cases fail.
    gateway, ib = await _build()
    own = gateway._transport.client_id  # noqa: SLF001
    trade = _open(None, client_id=own)
    trade.orderStatus.filled = filled
    trade.order.totalQuantity = total
    ib.open_list = [trade]

    snap = await gateway.get_leg(SYMBOL, client_order_id=str(ORDER_ID))

    from data_type_primitives import OrderState  # noqa: PLC0415

    assert snap is not None
    assert snap.state is not OrderState.FILLED


# --------------------------------------------------------------------------- B5


@pytest.mark.parametrize(
    "field",
    [
        pytest.param({"price": UNSET_DOUBLE}, id="unset-price"),
        pytest.param({"cum_qty": UNSET_DECIMAL}, id="unset-cum-qty"),
    ],
)
async def test_fill_with_unset_price_or_cum_qty_is_dropped(field: dict[str, Any]) -> None:
    transport, ib = _make()
    await transport.connect()
    ib.executions_result = [make_fill(HIST_ID, **field), make_fill(LIVE_ID)]

    result = await transport.get_fills(FILL_DAY)

    assert [fill.exec_id for fill, _fee in result] == [LIVE_ID]


# --------------------------------------------------------------------------- B6


def _position(position: Any, avg_cost: Any) -> SimpleNamespace:
    return SimpleNamespace(
        account=ACCT,
        contract=SimpleNamespace(
            symbol="AAPL",
            secType="STK",
            conId=265598,
            exchange="SMART",
            primaryExchange="NASDAQ",
            currency="USD",
        ),
        position=position,
        avgCost=avg_cost,
    )


async def test_position_with_unset_quantity_is_skipped() -> None:
    transport, ib = _make()
    await transport.connect()
    ib.position_rows = [_position(UNSET_DECIMAL, 100.0), _position(Decimal(5), 100.0)]

    positions = await transport.get_positions()

    assert [p.quantity for p in positions] == [Decimal(5)]


async def test_position_with_unset_avg_cost_reads_as_none() -> None:
    transport, ib = _make()
    await transport.connect()
    ib.position_rows = [_position(Decimal(5), UNSET_DOUBLE)]

    positions = await transport.get_positions()

    assert [p.avg_cost for p in positions] == [None]


# --------------------------------------------------------------------------- B7


def test_position_pnl_with_unset_position_reads_as_documented_zero() -> None:
    pnl = SimpleNamespace(
        account=ACCT,
        conId=265598,
        position=UNSET_DECIMAL,
        dailyPnL=None,
        unrealizedPnL=None,
        realizedPnL=None,
        value=None,
    )

    assert IbPositionPnL.from_pnl_single(pnl).position == Decimal(0)


# --------------------------------------------------------------------------- B8


def _depth_row(position: int, price: float, size: float) -> SimpleNamespace:
    """Raw depth update shaped like ib_async MktDepthData (bid side, insert)."""
    return SimpleNamespace(side=1, operation=0, position=position, price=price, size=size)


@pytest.mark.parametrize(
    ("price", "size"),
    [
        pytest.param(149.5, FINITE_UNSET_SIZE, id="unset-size"),
        pytest.param(UNSET_DOUBLE, 100.0, id="unset-price"),
    ],
)
async def test_depth_row_with_unset_price_or_size_is_not_published(
    price: float, size: float
) -> None:
    from ib_async import Contract  # noqa: PLC0415

    transport, ib = _make()
    await transport.connect()
    books: list[Any] = []
    handle = transport.subscribe(
        "depth",
        Contract(conId=265598, symbol="AAPL", secType="STK", exchange="SMART"),
        books.append,
    )
    ticker = ib._depth_ticker  # noqa: SLF001
    ticker.domTicks = [_depth_row(0, 150.0, 100.0), _depth_row(1, price, size)]
    ticker.updateEvent(ticker)
    handle.close()

    assert books[-1].bids == ((Decimal("150"), Decimal("100")),)


# --------------------------------------------------------------------------- B9


@pytest.mark.parametrize(
    ("price", "size"),
    [
        pytest.param(150.5, FINITE_UNSET_SIZE, id="unset-size"),
        pytest.param(UNSET_DOUBLE, 10, id="unset-price"),
    ],
)
async def test_trade_tick_with_unset_price_or_size_is_skipped(price: float, size: float) -> None:
    host = ConcreteSubscriptionsHost()
    received: list[Any] = []
    tick_time = dt.datetime(2024, 1, 1, 9, 30, tzinfo=dt.UTC)
    bad = SimpleNamespace(time=tick_time, price=price, size=size)
    valid = SimpleNamespace(time=tick_time, price=150.5, size=10)

    async with host.subscribe_trades("AAPL-USD", received.append):
        ticker = host._transport._ticker  # noqa: SLF001
        ticker.tickByTickAllLastEvent(bad)
        ticker.tickByTickAllLastEvent(valid)

    assert [(e.price, e.amount) for e in received] == [(Decimal("150.5"), Decimal(10))]


@pytest.mark.parametrize("tick_time", [None, EPOCH], ids=["none-time", "epoch-time"])
async def test_trade_tick_without_broker_time_is_published_with_receipt_timestamp(
    tick_time: dt.datetime | None,
) -> None:
    host = ConcreteSubscriptionsHost()
    received: list[Any] = []
    recent = dt.datetime(2026, 1, 1, tzinfo=dt.UTC).timestamp()
    tick = SimpleNamespace(time=tick_time, price=150.5, size=10)

    async with host.subscribe_trades("AAPL-USD", received.append):
        ticker = host._transport._ticker  # noqa: SLF001
        ticker.tickByTickAllLastEvent(tick)

    assert len(received) == 1
    assert received[0].timestamp > recent


# --------------------------------------------------------------------------- B10


def _bar(minute: int, *, close: Any = Decimal("150.5"), volume: Any = Decimal(1000)) -> Any:
    return SimpleNamespace(
        date=dt.datetime(2026, 10, 26, 13, minute, tzinfo=dt.UTC),
        open=Decimal("150"),
        high=Decimal("151"),
        low=Decimal("149.5"),
        close=close,
        volume=volume,
    )


async def test_bar_with_unset_volume_reads_as_zero_volume() -> None:
    transport = FakeTransport()
    transport._ib.reqHistoricalDataAsync = AsyncMock(
        return_value=[_bar(30, volume=UNSET_DECIMAL), _bar(31)]
    )
    host = ConcreteMarketDataHost(transport, FakeResolver())

    candles = await host.get_candles("AAPL-USD", interval="1m", limit=5)

    assert [c.volume for c in candles] == [Decimal(0), Decimal(1000)]


@pytest.mark.parametrize("bad_close", [float("nan"), UNSET_DOUBLE])
async def test_bar_with_nan_or_unset_close_is_skipped(bad_close: float) -> None:
    transport = FakeTransport()
    transport._ib.reqHistoricalDataAsync = AsyncMock(
        return_value=[_bar(30, close=bad_close), _bar(31)]
    )
    host = ConcreteMarketDataHost(transport, FakeResolver())

    candles = await host.get_candles("AAPL-USD", interval="1m", limit=5)

    assert [c.close for c in candles] == [Decimal("150.5")]


# --------------------------------------------------------------------------- B11


def test_unset_min_tick_sentinel_is_treated_as_unset() -> None:
    details = SimpleNamespace(
        contract=SimpleNamespace(conId=265598),
        minTick=FINITE_UNSET_SIZE,
        sizeIncrement=Decimal("1"),
        minSize=Decimal("1"),
        orderTypes="MKT,LMT",
    )

    with pytest.raises(ValueError, match="minTick"):
        IbTradingRules.from_contract_details(details)


# --------------------------------------------------------------------------- B12


@pytest.mark.parametrize("value", ["", "abc", repr(UNSET_DOUBLE)])
async def test_get_balance_with_unparseable_value_falls_back_to_zero(value: str) -> None:
    # #406 M5 intentionally changed this: an unparseable AvailableFunds now falls back to the
    # same currency's TotalCashValue instead of 0 (0 only when that is unparseable too).
    transport, ib = _make()
    await transport.connect()
    ib.account_value_rows = [
        SimpleNamespace(account=ACCT, currency="USD", tag="AvailableFunds", value=value),
        SimpleNamespace(account=ACCT, currency="USD", tag="TotalCashValue", value="1500.25"),
    ]

    assert await transport.get_balance("USD") == Decimal("1500.25")


# --------------------------------------------------------------------------- B13


async def test_distinct_nonnumeric_suffixes_are_published_as_separate_fills() -> None:
    transport, ib = _make()
    fills: list[Any] = []
    transport.subscribe_fills(fills.append)
    await transport.connect()

    ib.execDetailsEvent(None, make_fill("a.b.c.A"))
    ib.execDetailsEvent(None, make_fill("a.b.c.B"))

    assert [f.exec_id for f in fills] == ["a.b.c.A", "a.b.c.B"]


# --------------------------------------------------------------------------- B14


async def test_epoch_broker_time_and_receipt_sorts_last_and_is_not_published_as_epoch() -> None:
    transport, ib = _make()
    await transport.connect()
    # Both broker execution time and receipt time are the epoch: the time is unknown.
    unknown = make_fill(LIVE_ID)
    unknown.time = EPOCH
    unknown.execution.time = EPOCH
    # History row with a real broker execution time at 11:00.
    timed = make_fill(HIST_ID)
    timed.time = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.UTC)
    timed.execution.time = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.UTC)
    ib.executions_result = [unknown, timed]

    result = await transport.get_fills(FILL_DAY)

    assert [fill.exec_id for fill, _fee in result] == [HIST_ID, LIVE_ID]
    assert all(fill.time != EPOCH for fill, _fee in result)
