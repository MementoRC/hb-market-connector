"""Red tests for the ib_async 3 follow-ups of #406 (#157, PR #404 LOW findings).

* L1: a historical bar dated at the IB epoch is dropped, never published at timestamp 0.
* L2: direct transport trade subscribers never receive an unset price or size as a number.
* L3: a negative ``cumQty`` is dropped: no fill event, never observed, absent from get_fills.
* L4: a real zero ``avgFillPrice`` is kept when filled > 0; IB's unset sentinel stays None.
* L5: a numeric string converts straight to Decimal (no float round trip).
* L6: conversion works while the caller has the decimal ``FloatOperation`` trap enabled.
* L7: a complete fill survives a later incomplete duplicate at the same revision.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import datetime as dt
import decimal
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from market_connector.exchanges.interactive_brokers import _ib_numbers
from market_connector.exchanges.interactive_brokers.order_handle import OrderHandle

from ._doubles import make_fill
from .test_market_data_mixin import ConcreteMarketDataHost, FakeResolver, FakeTransport
from .test_v3_boundary_404_r6 import (
    FILL_DAY,
    FINITE_UNSET_SIZE,
    HIST_ID,
    LIVE_ID,
    PERM_ID,
    UNSET_DECIMAL,
    UNSET_DOUBLE,
    _make,
    _trade,
)

pytest.importorskip("ib_async")

EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
BASE = "0001f4e8.6700a1b2.01"


# --------------------------------------------------------------------------- L1


def _bar(date: Any) -> Any:
    return SimpleNamespace(
        date=date,
        open=Decimal("150"),
        high=Decimal("151"),
        low=Decimal("149.5"),
        close=Decimal("150.5"),
        volume=Decimal(1000),
    )


@pytest.mark.parametrize(
    "epoch_date",
    [
        pytest.param(EPOCH, id="aware-datetime"),
        pytest.param(dt.datetime(1970, 1, 1), id="naive-datetime"),  # noqa: DTZ001
        pytest.param(dt.date(1970, 1, 1), id="date"),
    ],
)
async def test_bar_dated_at_the_ib_epoch_is_dropped(epoch_date: Any) -> None:
    good = dt.datetime(2026, 10, 26, 13, 30, tzinfo=dt.UTC)
    transport = FakeTransport()
    transport._ib.reqHistoricalDataAsync = AsyncMock(return_value=[_bar(epoch_date), _bar(good)])
    host = ConcreteMarketDataHost(transport, FakeResolver())

    candles = await host.get_candles("AAPL-USD", interval="1m", limit=5)

    assert [c.timestamp for c in candles] == [good.timestamp()]


# --------------------------------------------------------------------------- L2


def _tick(price: float, size: float) -> SimpleNamespace:
    return SimpleNamespace(
        time=dt.datetime(2024, 1, 1, 9, 30, tzinfo=dt.UTC), price=price, size=size
    )


def _number_is_unset(value: Any) -> bool:
    return value is not None and _ib_numbers.is_unset(value)


async def _direct_trade_ticks(*ticks: SimpleNamespace) -> list[Any]:
    """Subscribe to "trades" on the transport itself and push *ticks* as one update."""
    from ib_async import Contract  # noqa: PLC0415

    transport, ib = _make()
    await transport.connect()
    received: list[Any] = []
    handle = transport.subscribe(
        "trades",
        Contract(conId=265598, symbol="AAPL", secType="STK", exchange="SMART"),
        received.append,
    )
    ticker = ib._tick_ticker  # noqa: SLF001
    ticker.tickByTicks = list(ticks)
    ticker.updateEvent(ticker)
    handle.close()
    return received


@pytest.mark.parametrize(
    ("price", "size"),
    [
        pytest.param(150.5, FINITE_UNSET_SIZE, id="unset-size"),
        pytest.param(UNSET_DOUBLE, 10.0, id="unset-price"),
        pytest.param(float("nan"), 10.0, id="nan-price"),
    ],
)
async def test_direct_trade_subscriber_never_receives_an_unset_price_or_size(
    price: float, size: float
) -> None:
    received = await _direct_trade_ticks(_tick(price, size), _tick(150.5, 10.0))

    assert not [t for t in received if _number_is_unset(t.price) or _number_is_unset(t.size)]


async def test_direct_trade_subscriber_still_receives_a_valid_tick() -> None:
    """Guard: normalising unset values must not swallow valid ticks."""
    received = await _direct_trade_ticks(_tick(UNSET_DOUBLE, 10.0), _tick(150.5, 10.0))

    assert [(Decimal(str(t.price)), Decimal(str(t.size))) for t in received[-1:]] == [
        (Decimal("150.5"), Decimal(10))
    ]


# --------------------------------------------------------------------------- L3


async def test_negative_cum_qty_is_never_observed_or_published() -> None:
    transport, ib = _make()
    fills: list[Any] = []
    transport.subscribe_fills(fills.append)
    await transport.connect()

    ib.execDetailsEvent(None, make_fill(LIVE_ID, cum_qty=-5))

    assert fills == []
    assert transport.observed_cum_qty(PERM_ID, None) is None


async def test_negative_cum_qty_does_not_block_a_later_valid_fill() -> None:
    """Guard: the dropped row is left unseen so a valid copy is still recorded."""
    transport, ib = _make()
    await transport.connect()

    ib.execDetailsEvent(None, make_fill(LIVE_ID, cum_qty=-5))
    ib.execDetailsEvent(None, make_fill(HIST_ID, cum_qty=10))

    assert transport.observed_cum_qty(PERM_ID, None) == Decimal(10)


async def test_get_fills_drops_a_negative_cum_qty_row() -> None:
    transport, ib = _make()
    await transport.connect()
    ib.executions_result = [make_fill(HIST_ID, cum_qty=-5), make_fill(LIVE_ID)]

    result = await transport.get_fills(FILL_DAY)

    assert [fill.exec_id for fill, _fee in result] == [LIVE_ID]
    assert all(fill.cum_qty >= 0 for fill, _fee in result)


async def test_get_fills_negative_cum_qty_is_not_observed() -> None:
    transport, ib = _make()
    await transport.connect()
    ib.executions_result = [make_fill(HIST_ID, cum_qty=-5)]

    await transport.get_fills(FILL_DAY)

    assert transport.observed_cum_qty(PERM_ID, None) is None


# --------------------------------------------------------------------------- L4


def test_zero_avg_fill_price_is_a_real_value_when_filled() -> None:
    handle = OrderHandle.from_trade(_trade(status="Filled", filled=5, avg_px=0.0))

    assert handle.avg_fill_price == Decimal(0)


def test_zero_avg_fill_price_is_a_real_value_when_partially_filled() -> None:
    handle = OrderHandle.from_trade(_trade(status="Submitted", filled=Decimal(3), avg_px=0.0))

    assert handle.avg_fill_price == Decimal(0)


def test_zero_avg_fill_price_with_nothing_filled_stays_unknown() -> None:
    """Guard (today's behaviour): IB reports 0.0 before any fill; that is not a price."""
    handle = OrderHandle.from_trade(_trade(status="Submitted", filled=0, avg_px=0.0))

    assert handle.avg_fill_price is None


@pytest.mark.parametrize("avg_px", [UNSET_DOUBLE, float("nan")])
def test_unset_avg_fill_price_stays_none_even_when_filled(avg_px: float) -> None:
    handle = OrderHandle.from_trade(_trade(status="Filled", filled=5, avg_px=avg_px))

    assert handle.avg_fill_price is None


def test_positive_avg_fill_price_is_kept_exactly() -> None:
    handle = OrderHandle.from_trade(_trade(status="Filled", filled=5, avg_px=101.25))

    assert handle.avg_fill_price == Decimal("101.25")


# --------------------------------------------------------------------------- L5


@pytest.mark.parametrize("text", ["0.1000000000000000055", "123456789.123456789123456789"])
def test_numeric_string_is_parsed_straight_to_decimal(text: str) -> None:
    assert _ib_numbers.decimal_or_none(text) == Decimal(text)
    assert _ib_numbers.size_or_none(text) == Decimal(text)


def test_tiny_numeric_string_does_not_underflow_to_zero() -> None:
    assert _ib_numbers.decimal_or_none("1e-400") == Decimal("1e-400")


@pytest.mark.parametrize(
    "text",
    ["1.7976931348623157e308", "170141183460469231731687303715884105727", "1e38", "nan", "inf"],
)
def test_unset_numeric_string_still_reads_as_none(text: str) -> None:
    assert _ib_numbers.decimal_or_none(text) is None


def test_invalid_numeric_string_is_never_a_number() -> None:
    assert _ib_numbers.decimal_from_str_or_none("abc") is None
    try:
        parsed = _ib_numbers.decimal_or_none("abc")
    except (ValueError, ArithmeticError):
        return
    assert parsed is None


# --------------------------------------------------------------------------- L6


@pytest.fixture
def float_trap() -> Any:
    with decimal.localcontext() as ctx:
        ctx.traps[decimal.FloatOperation] = True
        yield ctx


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(0.1, Decimal("0.1"), id="float"),
        pytest.param(-2.5, Decimal("-2.5"), id="negative-float"),
        pytest.param(7, Decimal(7), id="int"),
        pytest.param(Decimal("0.3"), Decimal("0.3"), id="decimal"),
        pytest.param(UNSET_DOUBLE, None, id="unset-double"),
        pytest.param(float("nan"), None, id="nan"),
    ],
)
def test_conversion_works_with_the_float_operation_trap_enabled(
    float_trap: Any, value: Any, expected: Decimal | None
) -> None:
    assert _ib_numbers.decimal_or_none(value) == expected


def test_unset_check_and_size_work_with_the_float_operation_trap_enabled(float_trap: Any) -> None:
    assert _ib_numbers.is_unset(UNSET_DOUBLE) is True
    assert _ib_numbers.is_unset(0.5) is False
    assert _ib_numbers.size_or_none(10.5) == Decimal("10.5")
    assert _ib_numbers.size_or_none(-1.5) is None
    assert _ib_numbers.size_or_none(UNSET_DECIMAL) is None


# --------------------------------------------------------------------------- L7


async def _fill_rows(*raw: Any) -> list[Any]:
    transport, ib = _make()
    await transport.connect()
    ib.executions_result = list(raw)
    return [fill for fill, _fee in await transport.get_fills(FILL_DAY)]


@pytest.mark.parametrize(
    "incomplete",
    [
        pytest.param({"price": UNSET_DOUBLE}, id="unset-price"),
        pytest.param({"shares": FINITE_UNSET_SIZE}, id="unset-size"),
    ],
)
@pytest.mark.parametrize(
    "complete_first", [True, False], ids=["complete-first", "incomplete-first"]
)
async def test_complete_row_survives_an_incomplete_duplicate_at_the_same_revision(
    incomplete: dict[str, float], complete_first: bool
) -> None:
    complete = make_fill(f"{BASE}.01", price=100.0)
    duplicate = make_fill(f"{BASE}.01", **incomplete)
    rows = [complete, duplicate] if complete_first else [duplicate, complete]

    fills = await _fill_rows(*rows)

    assert [(f.exec_id, f.price) for f in fills] == [(f"{BASE}.01", Decimal(100))]
