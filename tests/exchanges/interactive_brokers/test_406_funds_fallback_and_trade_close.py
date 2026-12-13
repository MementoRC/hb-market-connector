"""Red tests for #406 M5 and the Codex R3 LOW on PR #407.

* M5: a currency whose ``AvailableFunds`` is unparseable/unset falls back to that same
  currency's ``TotalCashValue`` (never to 0, unless that is unparseable too). Other
  currencies are unaffected.
* R3 LOW: ``_dispatch_trades`` judges the no-last-trade marker the way ib_async's wrapper
  does: per tick, against the close known when the tick was received (not the batch's final
  close), and with ``IBDefaults.isPrice`` semantics (a finite float/int that is neither -1
  nor None; a ``Decimal`` is not a price, so it never makes a (-1, 0) tick the marker).

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from .test_v3_boundary_404_r6 import ACCT, UNSET_DOUBLE, _make

pytest.importorskip("ib_async")


# --------------------------------------------------------------------------- M5


def _row(currency: str, tag: str, value: str) -> SimpleNamespace:
    return SimpleNamespace(account=ACCT, currency=currency, tag=tag, value=value)


async def _balance(rows: list[SimpleNamespace], currency: str) -> Decimal:
    transport, ib = _make()
    await transport.connect()
    ib.account_value_rows = rows
    return await transport.get_balance(currency)


@pytest.mark.parametrize("bad", ["", "abc", repr(UNSET_DOUBLE)])
async def test_unparseable_available_funds_falls_back_to_total_cash_value(bad: str) -> None:
    rows = [_row("USD", "AvailableFunds", bad), _row("USD", "TotalCashValue", "1500.25")]

    assert await _balance(rows, "USD") == Decimal("1500.25")


async def test_fallback_is_per_currency_and_leaves_parseable_currencies_alone() -> None:
    rows = [
        _row("USD", "AvailableFunds", "abc"),
        _row("USD", "TotalCashValue", "1500.25"),
        _row("EUR", "AvailableFunds", "700"),
        _row("EUR", "TotalCashValue", "900"),
    ]

    assert await _balance(rows, "USD") == Decimal("1500.25")
    assert await _balance(rows, "EUR") == Decimal(700)


async def test_fallback_uses_the_same_currencys_total_cash_value_only() -> None:
    rows = [
        _row("USD", "AvailableFunds", "abc"),
        _row("EUR", "TotalCashValue", "900"),
    ]

    assert await _balance(rows, "USD") == Decimal(0)


@pytest.mark.parametrize("bad", ["", "abc", repr(UNSET_DOUBLE)])
async def test_both_unparseable_keeps_zero(bad: str) -> None:
    rows = [_row("USD", "AvailableFunds", bad), _row("USD", "TotalCashValue", bad)]

    assert await _balance(rows, "USD") == Decimal(0)


async def test_parseable_available_funds_still_wins_over_total_cash_value() -> None:
    rows = [_row("USD", "AvailableFunds", "100"), _row("USD", "TotalCashValue", "1500.25")]

    assert await _balance(rows, "USD") == Decimal(100)


# --------------------------------------------------------------------------- R3 LOW


def _tick(price: float, size: float) -> SimpleNamespace:
    return SimpleNamespace(
        time=dt.datetime(2024, 1, 1, 9, 30, tzinfo=dt.UTC), price=price, size=size
    )


async def _index_batches(*batches: tuple[Any, list[SimpleNamespace]]) -> list[Any]:
    """Subscribe to "trades" on an IND contract and push each (close, ticks) as one update.

    The ticker's ``close`` is set to the batch's close before its update fires, so the
    first batch's close is what is known when its ticks are dispatched; a later batch's
    close change arrives after the earlier batch's ticks were received.
    """
    from ib_async import Contract  # noqa: PLC0415

    transport, ib = _make()
    await transport.connect()
    received: list[Any] = []
    contract = Contract(conId=416904, symbol="SPX", secType="IND", exchange="CBOE")
    handle = transport.subscribe("trades", contract, received.append)
    ticker = ib._tick_ticker  # noqa: SLF001
    ticker.contract = contract
    for close, ticks in batches:
        ticker.close = close
        ticker.tickByTicks = list(ticks)
        ticker.updateEvent(ticker)
    handle.close()
    return received


def _pairs(received: list[Any]) -> list[tuple[Decimal, Decimal]]:
    return [(Decimal(str(t.price)), Decimal(str(t.size))) for t in received]


async def test_index_minus_one_tick_received_before_a_positive_close_is_delivered() -> None:
    """ib_async decides per tick: with no close known when the (-1, 0) index tick arrives, it
    is a real value; a positive close that arrives AFTER it (same batch/update) must not
    retroactively turn it into the marker."""
    received = await _index_batches(
        (None, []),
        (100.0, [_tick(-1.0, 0.0), _tick(150.5, 10.0)]),
    )

    assert _pairs(received) == [(Decimal(-1), Decimal(0)), (Decimal("150.5"), Decimal(10))]


async def test_index_minus_one_tick_is_still_the_marker_once_a_close_is_known() -> None:
    """Guard: a positive float close known when the tick is received makes IND (-1, 0) the
    no-last-trade marker, exactly as the wrapper decides."""
    received = await _index_batches(
        (100.0, []),
        (100.0, [_tick(-1.0, 0.0), _tick(150.5, 10.0)]),
    )

    assert _pairs(received) == [(Decimal("150.5"), Decimal(10))]


async def test_integer_close_counts_as_a_price_like_the_wrapper() -> None:
    """Guard: IBDefaults.isPrice accepts a finite int, so an int close above 0 is a close."""
    received = await _index_batches(
        (100, []),
        (100, [_tick(-1.0, 0.0), _tick(150.5, 10.0)]),
    )

    assert _pairs(received) == [(Decimal("150.5"), Decimal(10))]


@pytest.mark.parametrize(
    "close",
    [
        pytest.param(Decimal("100"), id="positive-decimal"),
        pytest.param(True, id="bool"),
        pytest.param(float("inf"), id="infinite"),
        pytest.param(float("nan"), id="nan"),
    ],
)
async def test_close_that_is_not_an_ib_price_does_not_make_the_marker(close: Any) -> None:
    """IBDefaults.isPrice (objects.py ~1001): a finite float/int, not bool, not -1, not None.
    A close that fails it is no close for the wrapper, so an index (-1, 0) tick is delivered."""
    received = await _index_batches(
        (close, []),
        (close, [_tick(-1.0, 0.0), _tick(150.5, 10.0)]),
    )

    assert _pairs(received) == [(Decimal(-1), Decimal(0)), (Decimal("150.5"), Decimal(10))]
