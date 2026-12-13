"""Red tests for #406 M5 and the trade-close / model-code rounds on PR #408.

* M5: a currency whose ``AvailableFunds`` is unparseable/unset falls back to that same
  currency's ``TotalCashValue`` (never to 0, unless that is unparseable too). Other
  currencies are unaffected.
* Model codes: ib_async caches account values per modelCode. A model-specific row
  (non-empty ``modelCode``) never overrides the account-level row (``modelCode == ""``),
  whichever order the rows arrive in.
* No-last-trade marker: the trade subscribers of an index (IND) contract receive exactly the
  ticks the REAL ib_async wrapper treats as real trades. The tests here drive the installed
  ``ib_async.wrapper.Wrapper`` with IB-style messages (``priceSizeTick`` for the close,
  ``tickByTickAllLast`` for trades, one ``tcpDataArrived`` .. ``tcpDataProcessed`` cycle per
  network batch); nothing assigns ``ticker.close`` or ``ticker.tickByTicks`` by hand.

How the wrapper represents the marker: ``tickByTickAllLast`` judges each tick when it is
received (``_isNoLastTrade``, against ``ticker.close`` at that moment) and, for a marker,
appends a tick carrying ``defaults.emptyPrice`` / ``emptySize`` (-1 / 0). That tick is
value-identical to a real IND (-1, 0) tick, so only the order of the close update against the
tick distinguishes them. The tests therefore tell ticks apart by their wire time.

UNSET_DOUBLE: the wrapper does NOT convert it on input. A close tick of ``sys.float_info.max``
is stored as ``ticker.close`` and ``IBDefaults.isPrice`` accepts it (finite, not -1/None), so
the wrapper treats it as a known positive close: a later IND (-1, 0) tick is a marker.

No IB Gateway needed; IB is faked around a real wrapper.
"""

from __future__ import annotations

import gc
import sys
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from ._doubles import FakeClient, FakeEvent, MockIb
from .test_v3_boundary_404_r6 import ACCT, UNSET_DOUBLE, _make

pytest.importorskip("ib_async")

from ib_async import Contract, TickAttribLast  # noqa: E402
from ib_async._subscriptions import TickByTickSub  # noqa: E402
from ib_async.wrapper import Wrapper  # noqa: E402

# --------------------------------------------------------------------------- M5


def _row(currency: str, tag: str, value: str, model_code: str | None = None) -> SimpleNamespace:
    row = SimpleNamespace(account=ACCT, currency=currency, tag=tag, value=value)
    if model_code is not None:
        row.modelCode = model_code
    return row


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


# --------------------------------------------------------------------------- model codes


def _ordered(
    account_level: list[SimpleNamespace], model: list[SimpleNamespace], model_first: bool
) -> list[SimpleNamespace]:
    return [*model, *account_level] if model_first else [*account_level, *model]


@pytest.mark.parametrize("model_first", [False, True], ids=["account-first", "model-first"])
async def test_model_available_funds_row_never_overrides_the_account_level_row(
    model_first: bool,
) -> None:
    account_level = [
        _row("USD", "AvailableFunds", "100", ""),
        _row("USD", "TotalCashValue", "1500", ""),
    ]
    model = [_row("USD", "AvailableFunds", "999", "MODEL1")]

    rows = _ordered(account_level, model, model_first)

    assert await _balance(rows, "USD") == Decimal(100)


@pytest.mark.parametrize("model_first", [False, True], ids=["account-first", "model-first"])
async def test_model_total_cash_value_row_never_overrides_the_account_level_row(
    model_first: bool,
) -> None:
    account_level = [
        _row("USD", "AvailableFunds", "abc", ""),
        _row("USD", "TotalCashValue", "1500", ""),
    ]
    model = [_row("USD", "TotalCashValue", "9999", "MODEL1")]

    rows = _ordered(account_level, model, model_first)

    assert await _balance(rows, "USD") == Decimal(1500)


@pytest.mark.parametrize("model_first", [False, True], ids=["account-first", "model-first"])
async def test_unparseable_account_funds_with_valid_model_funds_uses_account_total_cash(
    model_first: bool,
) -> None:
    """The account-level AvailableFunds is unparseable, so the fallback is the account-level
    TotalCashValue; the model row's valid AvailableFunds and TotalCashValue are not used."""
    account_level = [
        _row("USD", "AvailableFunds", "abc", ""),
        _row("USD", "TotalCashValue", "1500", ""),
    ]
    model = [
        _row("USD", "AvailableFunds", "777", "MODEL1"),
        _row("USD", "TotalCashValue", "8888", "MODEL1"),
    ]

    rows = _ordered(account_level, model, model_first)

    assert await _balance(rows, "USD") == Decimal(1500)


# --------------------------------------------------------------------------- trade marker

_BASE_TIME = 1_700_000_000


class _WireClient(FakeClient):
    """FakeClient that also accepts the wire cancel a real subscription close sends."""

    def cancelTickByTickData(self, req_id: int) -> None:  # noqa: N802
        self._owner.event_log.append(f"wire-cancel-{req_id}")


class _WireIb(MockIb):
    """MockIb whose tick-by-tick requests go through a REAL ib_async Wrapper and registry."""

    def __init__(self) -> None:
        super().__init__()
        self.updateEvent = FakeEvent()  # noqa: N815  (read by Wrapper.tcpDataProcessed)
        self.pendingTickersEvent = FakeEvent()  # noqa: N815  (likewise)
        self.client = _WireClient(self)
        self.wrapper = Wrapper(self)
        self.tick_req_id: int | None = None

    def reqTickByTickData(  # noqa: N802
        self,
        contract: Any,
        tickType: str,  # noqa: N803
        numberOfTicks: int = 0,  # noqa: N803
        ignoreSize: bool = False,  # noqa: N803
    ) -> Any:
        """Mirror of ib_async.IB.reqTickByTickData without the socket send."""
        self.req_tick_by_tick_calls.append(contract)
        registry = self.wrapper.subscriptions
        existing = registry.find_market_data_for_contract(contract, tickType)
        if existing is not None:
            return existing.ticker
        req_id = self.client.getReqId()
        ticker = registry.get_or_create_ticker(contract)
        sub = TickByTickSub(reqId=req_id, contract=contract, ticker=ticker, tickType=tickType)
        with registry.sending(sub):
            pass
        self.tick_req_id = req_id
        return ticker

    def drop_connection(self) -> None:
        """What ib_async does when the socket goes: Client calls ``wrapper.connectionClosed()``
        (client.py ~327/538), which closes every subscription without a cancel (ending its
        ticker) and then ``reset()``s the wrapper and its registry."""
        self.wrapper.connectionClosed()

    def cancelTickByTickData(self, contract: Any, tickType: str) -> None:  # noqa: N802, N803
        """Mirror of ib_async.IB.cancelTickByTickData: closing the last stream ends the ticker."""
        self._cancel_tick_by_tick_calls.append((contract, tickType))
        sub = self.wrapper.subscriptions.find_market_data_for_contract(contract, tickType)
        if sub is not None:
            sub.close()


class _Stream:
    """One trades subscription fed by IB-style wire messages through the real wrapper."""

    def __init__(self, transport: Any, ib: _WireIb, contract: Contract) -> None:
        self.transport = transport
        self.ib = ib
        self.contract = contract
        self.received: list[Any] = []
        self.handle = transport.subscribe("trades", contract, self.received.append)

    def batch(self, *messages: tuple[Any, ...]) -> None:
        """Deliver *messages* as ONE network batch: arrive, decode each, then process."""
        wrapper = self.ib.wrapper
        req_id = self.ib.tick_req_id
        wrapper.tcpDataArrived()
        for message in messages:
            kind = message[0]
            if kind == "close":  # priceSizeTick, tickType 9 (CLOSE)
                wrapper.priceSizeTick(req_id, 9, message[1], 0)
            else:  # ("trade", wire_id, price, size): tickByTickAllLast
                _, wire_id, price, size = message
                wrapper.tickByTickAllLast(
                    req_id, 1, _BASE_TIME + wire_id, price, size, TickAttribLast(), "", ""
                )
        wrapper.tcpDataProcessed()

    @property
    def delivered(self) -> list[int]:
        """Wire ids of the ticks the transport subscribers received, in order."""
        return [int(t.time.timestamp()) - _BASE_TIME for t in self.received]

    @property
    def ticker(self) -> Any:
        return self.ib.wrapper.subscriptions.get_ticker(self.ib.tick_req_id)


async def _open(sec_type: str = "IND") -> _Stream:
    ib = _WireIb()
    ib.managed_accounts = [ACCT]
    from unittest.mock import patch  # noqa: PLC0415

    from market_connector.exchanges.interactive_brokers.specs import (  # noqa: PLC0415
        IbConnectionSpec,
    )
    from market_connector.exchanges.interactive_brokers.transport import (  # noqa: PLC0415
        IbGatewayTransport,
    )

    with patch("market_connector.exchanges.interactive_brokers.transport.IB", return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))
    await transport.connect()
    contract = Contract(conId=416904, symbol="SPX", secType=sec_type, exchange="CBOE")
    return _Stream(transport, ib, contract)


async def test_first_update_index_minus_one_tick_before_the_close_is_delivered() -> None:
    """First update of a stream: the (-1, 0) tick is received before any close is known, so the
    wrapper treats it as a real index value; a close later in the same batch must not turn it
    into the marker."""
    stream = await _open()

    stream.batch(("trade", 1, -1.0, 0.0), ("close", 100.0))

    assert stream.delivered == [1]


async def test_first_update_index_minus_one_tick_alone_is_delivered() -> None:
    stream = await _open()

    stream.batch(("trade", 1, -1.0, 0.0))

    assert stream.delivered == [1]


async def test_trades_on_each_side_of_a_close_update_in_one_batch() -> None:
    """Real before the close arrives, marker after it, within one batch (first update)."""
    stream = await _open()

    stream.batch(
        ("trade", 1, -1.0, 0.0),  # no close yet: real
        ("close", 100.0),
        ("trade", 2, -1.0, 0.0),  # close known: marker
        ("trade", 3, 150.5, 10.0),
    )

    assert stream.delivered == [1, 3]


async def test_trades_on_each_side_of_a_close_update_in_a_later_batch() -> None:
    stream = await _open()
    stream.batch(("trade", 1, 150.0, 5.0))

    stream.batch(
        ("trade", 2, -1.0, 0.0),  # still no close: real
        ("close", 100.0),
        ("trade", 3, -1.0, 0.0),  # close known: marker
        ("trade", 4, 151.0, 5.0),
    )

    assert stream.delivered == [1, 2, 4]


async def test_close_arriving_earlier_in_the_same_batch_makes_the_tick_a_marker() -> None:
    """The close changes inside the batch, before the tick: the tick is the marker and is not
    published, even though no close was known at the end of the previous update."""
    stream = await _open()
    stream.batch(("trade", 1, 150.0, 5.0))

    stream.batch(("close", 100.0), ("trade", 2, -1.0, 0.0), ("trade", 3, 151.0, 5.0))

    assert stream.delivered == [1, 3]


async def test_marker_is_dropped_once_a_close_is_known_from_an_earlier_batch() -> None:
    stream = await _open()
    stream.batch(("close", 100.0))

    stream.batch(("trade", 1, -1.0, 0.0), ("trade", 2, 150.5, 10.0))

    assert stream.delivered == [2]


async def test_index_minus_one_tick_without_any_close_is_delivered_across_batches() -> None:
    stream = await _open()

    stream.batch(("trade", 1, -1.0, 0.0))
    stream.batch(("trade", 2, 150.5, 10.0))
    stream.batch(("trade", 3, -1.0, 0.0))

    assert stream.delivered == [1, 2, 3]


@pytest.mark.parametrize(
    "close", [float("inf"), float("nan"), -1.0], ids=["inf", "nan", "minus-one"]
)
async def test_a_close_that_is_not_an_ib_price_does_not_make_the_marker(close: float) -> None:
    """IBDefaults.isPrice rejects inf, NaN and -1 (the empty price): the wrapper sees no close,
    so an index (-1, 0) tick stays a real value."""
    stream = await _open()
    stream.batch(("close", close))

    stream.batch(("trade", 1, -1.0, 0.0), ("trade", 2, 150.5, 10.0))

    assert stream.delivered == [1, 2]


async def test_non_index_minus_one_zero_tick_is_always_the_marker() -> None:
    """A contract that trades (secType not IND/"") has the marker whichever tick comes first."""
    stream = await _open(sec_type="STK")

    stream.batch(("trade", 1, -1.0, 0.0), ("close", 100.0), ("trade", 2, -1.0, 0.0))
    stream.batch(("trade", 3, 150.5, 10.0))

    assert stream.delivered == [3]


async def test_first_update_after_resubscribe_delivers_a_real_index_minus_one_tick() -> None:
    """A resubscribe gives the wrapper a NEW ticker with no close; the close known on the old
    ticker must not make the first (-1, 0) tick of the new stream a marker."""
    stream = await _open()
    stream.batch(("close", 100.0))
    stream.batch(("trade", 1, -1.0, 0.0))  # marker on the old ticker
    old_ticker = stream.ticker

    stream.transport.resubscribe_all(cancel_old=True)

    assert stream.ticker is not old_ticker
    assert stream.ticker.close is None or stream.ticker.close != 100.0
    stream.batch(("trade", 2, -1.0, 0.0), ("close", 100.0))
    assert stream.delivered == [2]


async def test_marker_after_resubscribe_is_dropped_once_the_new_close_is_known() -> None:
    stream = await _open()
    stream.transport.resubscribe_all(cancel_old=True)

    stream.batch(("close", 100.0), ("trade", 1, -1.0, 0.0), ("trade", 2, 150.5, 10.0))

    assert stream.delivered == [2]


async def test_resubscribe_after_a_full_reconnect_also_starts_without_a_close() -> None:
    """Through the transport's real path: ib_async resets its wrapper (connectionClosed) and
    fires disconnectedEvent; the supervisor reconnects and re-requests the streams."""
    stream = await _open()
    transport = stream.transport

    async def no_wait(_delay: float) -> None:
        return None

    transport._sleep = no_wait
    stream.batch(("close", 100.0))
    old_ticker = stream.ticker

    stream.ib.wrapper.connectionClosed()  # what ib_async does when the socket goes
    stream.ib.simulate_drop()  # ... then fires disconnectedEvent
    assert transport._supervisor is not None
    await transport._supervisor

    assert stream.ticker is not old_ticker
    assert stream.ticker.close is None or stream.ticker.close != 100.0
    stream.batch(("trade", 1, -1.0, 0.0), ("close", 100.0))  # real: no close known yet
    stream.batch(("trade", 2, -1.0, 0.0), ("trade", 3, 150.5, 10.0))  # marker: close known

    assert stream.delivered == [1, 3]


# --------------------------------------------------------------------------- hook state


def _l1_marker(stream: _Stream, price: float = -1.0, size: float = 0.0) -> None:
    """One L1 last-price tick (tickType 4); by default IB's no-last-trade marker (-1, 0)."""
    wrapper = stream.ib.wrapper
    wrapper.tcpDataArrived()
    wrapper.priceSizeTick(stream.ib.tick_req_id, 4, price, size)
    wrapper.tcpDataProcessed()


async def test_repeated_l1_markers_do_not_accumulate_references_to_the_ticker() -> None:
    """Only a tick-by-tick trade used to clear the hook's bookkeeping, so L1 markers on a
    long-lived ticker piled up. Whatever the transport keeps must stay bounded."""
    stream = await _open(sec_type="STK")
    ticker = stream.ticker
    _l1_marker(stream)
    baseline = sys.getrefcount(ticker)

    for _ in range(1000):
        _l1_marker(stream)

    assert sys.getrefcount(ticker) == baseline


async def _refs_to_a_ticker_after_reset(*, markers: bool) -> int:
    """References still held to a ticker after a wrapper reset and a fresh subscription.

    Both runs send the same L1 traffic (same updates, same tcpDataProcessed cycles, so the
    same refs held by ib_async/eventkit); only whether the ticks are markers differs."""
    stream = await _open(sec_type="STK")
    for _ in range(10):
        _l1_marker(stream, *((-1.0, 0.0) if markers else (100.0, 1.0)))
    old = stream.ticker

    stream.ib.drop_connection()  # connectionClosed(): the wrapper and registry reset
    stream.transport.resubscribe_all(cancel_old=False)  # new ticker; the old one is unused
    gc.collect()

    return sys.getrefcount(old)


async def test_a_wrapper_reset_leaves_no_extra_references_to_the_old_ticker() -> None:
    """Compared with the same traffic of non-marker ticks, the old ticker is held no longer."""
    control = await _refs_to_a_ticker_after_reset(markers=False)

    assert await _refs_to_a_ticker_after_reset(markers=True) == control


# --------------------------------------------------------------------------- shared ticks


async def test_other_ticker_consumers_see_the_tick_exactly_as_ib_async_produced_it() -> None:
    """An independent listener on the same ticker's updateEvent reads ticker.tickByTicks: it
    must see the marker as (-1, 0), not NaN, while transport subscribers never get it."""
    stream = await _open(sec_type="STK")
    seen: list[list[tuple[float, float]]] = []

    def other_consumer(ticker: Any) -> None:
        seen.append([(t.price, t.size) for t in ticker.tickByTicks])

    stream.ticker.updateEvent += other_consumer

    stream.batch(("trade", 1, -1.0, 0.0), ("trade", 2, 150.5, 10.0))

    assert seen == [[(-1.0, 0.0), (150.5, 10.0)]]
    assert stream.delivered == [2]


async def test_real_index_minus_one_tick_is_unchanged_for_all_consumers() -> None:
    stream = await _open()
    seen: list[list[tuple[float, float]]] = []
    stream.ticker.updateEvent += lambda ticker: seen.append(
        [(t.price, t.size) for t in ticker.tickByTicks]
    )

    stream.batch(("trade", 1, -1.0, 0.0))

    assert seen == [[(-1.0, 0.0)]]
    assert stream.delivered == [1]


async def test_unset_double_close_is_stored_by_the_wrapper_as_a_known_close() -> None:
    """Premise: the wrapper does not convert UNSET_DOUBLE on input; ticker.close becomes the
    finite sentinel and isPrice accepts it."""
    stream = await _open()

    stream.batch(("close", UNSET_DOUBLE))

    assert stream.ticker.close == sys.float_info.max


async def test_index_minus_one_tick_after_an_unset_double_close_is_what_the_wrapper_says() -> None:
    """The wrapper counts a float-max close as a positive close, so a later IND (-1, 0) tick is
    the marker and is not published (the transport must agree with the wrapper)."""
    stream = await _open()
    stream.batch(("close", UNSET_DOUBLE))

    stream.batch(("trade", 1, -1.0, 0.0), ("trade", 2, 150.5, 10.0))

    assert stream.delivered == [2]


async def test_index_minus_one_tick_before_an_unset_double_close_is_delivered() -> None:
    """The tick is received before the close (even an unset one): real, per the wrapper."""
    stream = await _open()

    stream.batch(("trade", 1, -1.0, 0.0), ("close", UNSET_DOUBLE), ("trade", 2, -1.0, 0.0))

    assert stream.delivered == [1]
