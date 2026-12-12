"""Red tests, round 3: ib_async 3 review findings H3, H4, H6, H7, H8 (#157, PR #404).

* H3: the ib_async 3.1 "is older than" handshake refusal is a version refusal, not a generic
  ConnectionError that the reconnect supervisor retries forever.
* H4: a historical bar with an unset OHLC field is skipped; the request is not aborted.
* H6: get_fills() orders rows by broker execution time, not by local receipt time.
* H7: tick and size Decimals from ib_async 3 are kept exact (no float round-trip).
* H8: a fractional position quantity from ib_async 3 is kept exact (no float round-trip).

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import IbVersionIncompatibleError
from market_connector.exchanges.interactive_brokers.pnl import IbPositionPnL
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.trading_rules import IbTradingRules
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from ._doubles import MockIb, make_fill
from .test_connect_retry import _script
from .test_connection_lifecycle import _make as _make_lifecycle
from .test_market_data_mixin import ConcreteMarketDataHost, FakeResolver, FakeTransport

pytest.importorskip("ib_async")

_IB_PATH = "market_connector.exchanges.interactive_brokers.transport.IB"
ACCT = "DU1111111"
LIVE_ID = "0001f4e8.6700a1b2.01.01"
HIST_ID = "0001f4e8.6700a1b3.01.01"
# ib_async 3.1 client.py: "TWS / IB Gateway server version N is older than 226 (TWS API 10.51)"
_OLDER_THAN = (
    "TWS / IB Gateway server version 200 is older than 226 (TWS API 10.51), "
    "the oldest ib_async supports"
)


def _make() -> tuple[IbGatewayTransport, MockIb]:
    ib = MockIb()
    ib.managed_accounts = [ACCT]
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))

    async def fake_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    transport._sleep = fake_sleep
    return transport, ib


# --------------------------------------------------------------------------- H3


async def test_older_than_handshake_refusal_fails_fast_as_version_error() -> None:
    transport, ib, delays = _make_lifecycle()
    _script(
        ib,
        [ConnectionError("handshake closed")] * 10,
        before_raise=lambda: ib.client.apiError.emit(_OLDER_THAN),
    )

    with pytest.raises(IbVersionIncompatibleError) as excinfo:
        await transport.connect()

    assert len(ib.connect_calls) == 1
    assert delays == []
    assert "#59" in str(excinfo.value)


# --------------------------------------------------------------------------- H4


async def test_historical_bar_with_unset_ohlc_is_skipped_without_aborting() -> None:
    transport = FakeTransport()
    unset_open = SimpleNamespace(
        date=dt.datetime(2026, 10, 26, 13, 31, tzinfo=dt.UTC),
        open=None,
        high=Decimal("151"),
        low=Decimal("149.5"),
        close=Decimal("150.5"),
        volume=Decimal(1000),
    )
    valid = SimpleNamespace(
        date=dt.datetime(2026, 10, 26, 13, 30, tzinfo=dt.UTC),
        open=Decimal("150"),
        high=Decimal("151"),
        low=Decimal("149.5"),
        close=Decimal("150.5"),
        volume=Decimal(1000),
    )
    transport._ib.reqHistoricalDataAsync = AsyncMock(return_value=[unset_open, valid])
    host = ConcreteMarketDataHost(transport, FakeResolver())

    candles = await host.get_candles("AAPL-USD", interval="1m", limit=5)

    assert [c.open for c in candles] == [Decimal("150")]


# --------------------------------------------------------------------------- H6


async def test_get_fills_orders_by_broker_execution_time_not_receipt_time() -> None:
    transport, ib = _make()
    await transport.connect()
    # Cached live fill: local receipt time (12:00) is later than its broker execution time (10:00).
    live = make_fill(LIVE_ID)
    live.time = dt.datetime(2026, 1, 2, 12, 0, tzinfo=dt.UTC)
    live.execution.time = dt.datetime(2026, 1, 2, 10, 0, tzinfo=dt.UTC)
    # History row: receipt time and broker execution time are both 11:00.
    hist = make_fill(HIST_ID)
    hist.time = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.UTC)
    hist.execution.time = dt.datetime(2026, 1, 2, 11, 0, tzinfo=dt.UTC)
    ib.executions_result = [hist, live]

    result = await transport.get_fills(dt.datetime(2026, 1, 1, tzinfo=dt.UTC))

    assert [fill.exec_id for fill, _fee in result] == [LIVE_ID, HIST_ID]


# --------------------------------------------------------------------------- H7


def test_tick_and_size_decimals_are_preserved_exactly() -> None:
    exact = Decimal("1.00000000000000000001")
    details = SimpleNamespace(
        contract=SimpleNamespace(conId=265598),
        minTick=exact,
        sizeIncrement=exact,
        minSize=exact,
        orderTypes="MKT,LMT",
    )

    rules = IbTradingRules.from_contract_details(details)

    assert rules.min_tick == exact
    assert rules.size_increment == exact
    assert rules.min_size == exact


# --------------------------------------------------------------------------- H8


def test_fractional_position_quantity_is_preserved_exactly() -> None:
    exact = Decimal("1.00000000000000000001")
    pnl = SimpleNamespace(
        account=ACCT,
        conId=265598,
        position=exact,
        dailyPnL=None,
        unrealizedPnL=None,
        realizedPnL=None,
        value=None,
    )

    assert IbPositionPnL.from_pnl_single(pnl).position == exact
