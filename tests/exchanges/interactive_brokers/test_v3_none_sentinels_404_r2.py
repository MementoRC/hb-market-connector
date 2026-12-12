"""Red tests for ib_async 3 None-sentinel handling, round-2 review (#157, PR #404).

* G1: one incomplete execution must not make get_fills() raise or hide the valid fills.
* G2: ib_async 3.1.0 keeps the first payload per execId (a same-connection replay cannot recover
  a dropped incomplete live fill), so the transport must say so at WARNING with the execId.
* G4: a v3 historical bar with volume=None keeps the candle (volume 0, per CandleData's
  "0 if exchange reports no volume") and does not abort the request.
* G5: decimal_or_none keeps a Decimal just below the 1e38 cutoff exact (copy_abs semantics),
  and reads a Decimal at the old UNSET_DOUBLE magnitude as unset (round 6).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from decimal import Decimal, Inexact, localcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from market_connector.exchanges.interactive_brokers._ib_numbers import decimal_or_none
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import (
    FillEvent,
    IbGatewayTransport,
)

from ._doubles import MockIb, make_fill
from .test_market_data_mixin import ConcreteMarketDataHost, FakeResolver, FakeTransport

pytest.importorskip("ib_async")

_IB_PATH = "market_connector.exchanges.interactive_brokers.transport.IB"
_TRANSPORT_LOGGER = "market_connector.exchanges.interactive_brokers.transport"
ACCT = "DU1111111"
GOOD_ID = "0001f4e8.6700a1b2.01.01"
BAD_ID = "0001f4e8.6700a1b3.01.01"


def _make() -> tuple[IbGatewayTransport, MockIb]:
    ib = MockIb()
    ib.managed_accounts = [ACCT]
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))

    async def fake_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    transport._sleep = fake_sleep
    return transport, ib


# --------------------------------------------------------------------------- G1


async def test_get_fills_skips_incomplete_execution_and_returns_valid() -> None:
    transport, ib = _make()
    await transport.connect()
    bad = make_fill(BAD_ID)
    bad.execution.price = None
    ib.executions_result = [bad, make_fill(GOOD_ID)]

    result = await transport.get_fills(dt.datetime(2026, 1, 1, tzinfo=dt.UTC))

    assert [fill.exec_id for fill, _fee in result] == [GOOD_ID]


# --------------------------------------------------------------------------- G2


async def test_incomplete_live_fill_warns_with_exec_id_and_reconnect_hint(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport, ib = _make()
    fills: list[FillEvent] = []
    transport.subscribe_fills(fills.append)
    await transport.connect()
    incomplete = make_fill(BAD_ID)
    incomplete.execution.shares = None

    with caplog.at_level(logging.WARNING, logger=_TRANSPORT_LOGGER):
        ib.execDetailsEvent(None, incomplete)

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(BAD_ID in m and "reconnect" in m.lower() for m in messages)


# --------------------------------------------------------------------------- G4


async def test_historical_bar_with_unset_volume_is_kept() -> None:
    transport = FakeTransport()
    bars = [
        SimpleNamespace(
            date=dt.datetime(2026, 10, 26, 13, 30, tzinfo=dt.UTC),
            open=Decimal("150"),
            high=Decimal("151"),
            low=Decimal("149.5"),
            close=Decimal("150.5"),
            volume=vol,
        )
        for vol in (None, Decimal(1000))
    ]
    transport._ib.reqHistoricalDataAsync = AsyncMock(return_value=bars)
    host = ConcreteMarketDataHost(transport, FakeResolver())

    candles = await host.get_candles("AAPL-USD", interval="1m", limit=5)

    assert [c.volume for c in candles] == [Decimal(0), Decimal(1000)]


# --------------------------------------------------------------------------- G5

# Just below the 1e38 unset cutoff (round 6): 39 significant nines, far beyond prec=5.
_JUST_BELOW = Decimal("9.999999999999999999999999999999999999999E+37")


def test_decimal_just_below_sentinel_survives_low_context_precision() -> None:
    with localcontext() as ctx:
        ctx.prec = 5
        assert decimal_or_none(_JUST_BELOW) == _JUST_BELOW
        assert decimal_or_none(_JUST_BELOW.copy_negate()) == _JUST_BELOW.copy_negate()


def test_decimal_check_does_not_trip_inexact_trap() -> None:
    with localcontext() as ctx:
        ctx.prec = 5
        ctx.traps[Inexact] = True
        assert decimal_or_none(_JUST_BELOW) == _JUST_BELOW


def test_old_sentinel_magnitude_decimal_reads_as_unset() -> None:
    # Round 6 cutoff: any Decimal with abs >= 1e38 is unset, including the old UNSET_DOUBLE repr.
    assert decimal_or_none(Decimal("1.7976931348623156E+308")) is None
